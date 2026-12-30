"""SQLite persistence layer for hermes-telemetry.

Per-thread connections (threading.local) + WAL mode for safe concurrent writes
from parallel cron jobs. See ONBOARDING.md for the concurrency rationale.

Public API used by __init__.py (hooks) and stats.py (/stats command):
  start_run(session_id, model, platform, cron_job_id=None, parent_session_id=None)
  end_run(session_id, status, ended_at=None)
  record_llm_call(session_id, ts, model, provider, tokens_in, tokens_out,
                  cost_usd, latency_ms,
                  cache_read_tokens=0, cache_write_tokens=0, reasoning_tokens=0,
                  estimated=False, provider_assumed=False, moa_preset=None,
                  turn_id=None, task_id=None, api_request_id=None)
  record_tool_call(session_id, ts, tool_name, ok, latency_ms,
                   turn_id=None, tool_call_id=None)
  record_llm_call_error(session_id, ts, ...)   # per-attempt failure ledger (v18)
  prune_llm_call_errors(conn, days)            # age-based ledger retention
  set_sender(session_id, sender_id)
  get_run(session_id)          -> dict | None
  stats_summary(window_hours)  -> dict
  cost_by_job(window_hours)    -> list[dict]
  recent_runs(limit)           -> list[dict]

Budget support (used by budget.py):
  spend_by_scope(scope, scope_id, since_iso) -> dict
  try_budget_alert(scope, scope_id, window, period_key, level, spent, limit) -> bool
  list_cron_job_ids(since_iso) -> list[str]
  list_sender_ids(since_iso)   -> list[str]
  stats_by_provider(window_hours) -> list[dict]
  stats_by_model(window_hours)    -> list[dict]
"""

from __future__ import annotations

import contextlib
import logging
import os
import sqlite3
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

try:
    from . import paths
except ImportError:  # pragma: no cover - db.py loaded standalone (no package context)
    import paths

logger = logging.getLogger(__name__)

_SCHEMA_VERSION = 21
_local = threading.local()

# Serializes first-time schema setup across threads. Each thread opens its own
# connection (per-thread design), but DDL (CREATE/ALTER) run concurrently can
# raise SQLITE_LOCKED — which busy_timeout does NOT retry. Holding this lock
# while migrating is cheap (only the first connect per thread) and removes the
# race when many cron jobs start at once.
_schema_lock = threading.Lock()


def _get_db_path() -> Path:
    return paths.get_db_path()


def _get_conn() -> sqlite3.Connection:
    """Return the per-thread SQLite connection, creating it on first access."""
    if not getattr(_local, "conn", None):
        db_path = _get_db_path()
        conn = sqlite3.connect(str(db_path), isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        # busy_timeout MUST be set before journal_mode=WAL: switching a fresh,
        # contested DB to WAL needs a brief lock, and with the default timeout
        # of 0 a concurrent switch fails immediately with "database is locked".
        # 30s gives enough headroom for CI environments with slow or
        # network-backed filesystems where concurrent writes contend.
        conn.execute("PRAGMA busy_timeout=30000")
        # Keep WAL initialization in the same critical section as schema setup.
        # `PRAGMA journal_mode=WAL` takes a database-level lock and can race with
        # concurrent first connections before the per-process schema lock otherwise.
        with _schema_lock:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            _ensure_schema(conn)
        _local.conn = conn
    return _local.conn


def _column_exists(conn: sqlite3.Connection, table: str, column: str) -> bool:
    cur = conn.execute(f"SELECT 1 FROM pragma_table_info('{table}') WHERE name = ?", (column,))
    return cur.fetchone() is not None


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, typedef: str) -> None:
    """Idempotently add ``column`` to ``table``.

    Distinguishes "already exists" (benign — skip) from any other
    ``OperationalError`` like ``SQLITE_LOCKED`` or I/O failure (transient —
    must re-raise so the surrounding migration is NOT marked applied and the
    next connect retries). Catching ``OperationalError`` blindly and then
    marking the version as applied is what produced the v7 silent-skip bug
    (issue: provider_assumed column missing on DBs that show schema_version=7).
    """
    if _column_exists(conn, table, column):
        return
    conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {typedef}")


def _ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript("""
        CREATE TABLE IF NOT EXISTS schema_version (
            version  INTEGER PRIMARY KEY,
            applied_at TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS runs (
            session_id   TEXT PRIMARY KEY,
            platform     TEXT,
            cron_job_id  TEXT,
            model        TEXT,
            provider     TEXT,
            started_at   TEXT NOT NULL,
            ended_at     TEXT,
            status       TEXT DEFAULT 'running',
            tokens_in    INTEGER DEFAULT 0,
            tokens_out   INTEGER DEFAULT 0,
            cost_usd     REAL DEFAULT 0.0,
            duration_ms  INTEGER,
            api_calls    INTEGER DEFAULT 0,
            tool_calls   INTEGER DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS llm_calls (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT NOT NULL,
            ts          TEXT NOT NULL,
            model       TEXT,
            provider    TEXT,
            tokens_in   INTEGER DEFAULT 0,
            tokens_out  INTEGER DEFAULT 0,
            cost_usd    REAL DEFAULT 0.0,
            latency_ms  INTEGER
        );

        CREATE TABLE IF NOT EXISTS tool_calls (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id  TEXT NOT NULL,
            ts          TEXT NOT NULL,
            tool_name   TEXT NOT NULL,
            ok          INTEGER NOT NULL DEFAULT 1,
            latency_ms  INTEGER
        );

        CREATE INDEX IF NOT EXISTS idx_runs_started    ON runs(started_at);
        CREATE INDEX IF NOT EXISTS idx_runs_platform   ON runs(platform);
        CREATE INDEX IF NOT EXISTS idx_runs_cron_job   ON runs(cron_job_id);
        CREATE INDEX IF NOT EXISTS idx_llm_session     ON llm_calls(session_id);
        CREATE INDEX IF NOT EXISTS idx_llm_ts          ON llm_calls(ts);
        CREATE INDEX IF NOT EXISTS idx_tool_session    ON tool_calls(session_id);
        CREATE INDEX IF NOT EXISTS idx_tool_name       ON tool_calls(tool_name);
    """)

    # Insert v1 marker if not already present
    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (1, ?)",
        (_utcnow(),),
    )

    # Apply migrations in order
    _migrate_v2(conn)
    _migrate_v3(conn)
    _migrate_v4(conn)
    _migrate_v5(conn)
    _migrate_v6(conn)
    _migrate_v7(conn)
    _migrate_v8(conn)
    _migrate_v9(conn)
    _migrate_v10(conn)
    _migrate_v11(conn)
    _migrate_v12(conn)
    _migrate_v13(conn)
    _migrate_v14(conn)
    _migrate_v15(conn)
    _migrate_v16(conn)
    _migrate_v17(conn)
    _migrate_v18(conn)
    _migrate_v19(conn)
    _migrate_v20(conn)
    _migrate_v21(conn)


def _migrate_v2(conn: sqlite3.Connection) -> None:
    """Add v2 columns: cache tokens + estimated flag on llm_calls;
    parent_session_id + estimated_llm_calls on runs."""
    # Check if migration already applied
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 2")
    if cur.fetchone() is not None:
        return

    for col, typedef in (
        ("cache_read_tokens", "INTEGER DEFAULT 0"),
        ("cache_write_tokens", "INTEGER DEFAULT 0"),
        ("reasoning_tokens", "INTEGER DEFAULT 0"),
        ("estimated", "INTEGER DEFAULT 0"),
    ):
        _add_column_if_missing(conn, "llm_calls", col, typedef)

    for col, typedef in (
        ("parent_session_id", "TEXT"),
        ("estimated_llm_calls", "INTEGER DEFAULT 0"),
    ):
        _add_column_if_missing(conn, "runs", col, typedef)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (2, ?)",
        (_utcnow(),),
    )


def _migrate_v3(conn: sqlite3.Connection) -> None:
    """Add v3 schema: sender_id on runs (for per-sender budgets) and the
    budget_alerts table (anti-spam ledger for budget notifications)."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 3")
    if cur.fetchone() is not None:
        return

    _add_column_if_missing(conn, "runs", "sender_id", "TEXT")

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS budget_alerts (
            id          INTEGER PRIMARY KEY AUTOINCREMENT,
            scope       TEXT NOT NULL,
            scope_id    TEXT NOT NULL DEFAULT '',
            window      TEXT NOT NULL,
            period_key  TEXT NOT NULL,
            level       TEXT NOT NULL,
            fired_at    TEXT NOT NULL,
            spent_usd   REAL,
            limit_usd   REAL,
            UNIQUE(scope, scope_id, window, period_key, level)
        );

        CREATE INDEX IF NOT EXISTS idx_runs_sender ON runs(sender_id);
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (3, ?)",
        (_utcnow(),),
    )


def _migrate_v4(conn: sqlite3.Connection) -> None:
    """Add v4 schema: cache tokens on runs table for per-session/cron breakdown."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 4")
    if cur.fetchone() is not None:
        return

    for col in ("cache_read_tokens", "cache_write_tokens"):
        _add_column_if_missing(conn, "runs", col, "INTEGER DEFAULT 0")

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (4, ?)",
        (_utcnow(),),
    )


def _migrate_v5(conn: sqlite3.Connection) -> None:
    """Add v5 schema: known_free_models table for free→paid transition alerts."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 5")
    if cur.fetchone() is not None:
        return

    conn.execute("""
        CREATE TABLE IF NOT EXISTS known_free_models (
            model         TEXT NOT NULL,
            provider      TEXT NOT NULL DEFAULT '',
            first_seen_at TEXT NOT NULL,
            PRIMARY KEY (model, provider)
        )
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (5, ?)",
        (_utcnow(),),
    )


def _migrate_v6(conn: sqlite3.Connection) -> None:
    """Add v6 schema: free_paid_transitions table — historical record of
    every model that flipped from $0 to a paid charge. Powers the free→paid
    widget rendered inside TelemetryPage. One row per (model, provider) —
    first flip wins."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 6")
    if cur.fetchone() is not None:
        return

    conn.execute("""
        CREATE TABLE IF NOT EXISTS free_paid_transitions (
            model                TEXT NOT NULL,
            provider             TEXT NOT NULL DEFAULT '',
            detected_at          TEXT NOT NULL,
            session_id           TEXT,
            first_paid_cost_usd  REAL NOT NULL DEFAULT 0.0,
            first_free_seen_at   TEXT,
            PRIMARY KEY (model, provider)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_free_paid_detected ON free_paid_transitions(detected_at)"
    )

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (6, ?)",
        (_utcnow(),),
    )


def _migrate_v7(conn: sqlite3.Connection) -> None:
    """Add v7 schema: provider_assumed flag on llm_calls and a per-session
    counter on runs (issue #42).

    Marks calls whose cost used a provider-assumed rate — a source-ineligible
    (OpenRouter) price applied to a call another provider served, because no
    source-eligible price existed. The cost is real spend; the flag only lets
    stats / dashboard surface it as 'assumed' so the user can pin the rate."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 7")
    if cur.fetchone() is not None:
        return

    _add_column_if_missing(conn, "llm_calls", "provider_assumed", "INTEGER DEFAULT 0")
    _add_column_if_missing(conn, "runs", "provider_assumed_calls", "INTEGER DEFAULT 0")

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (7, ?)",
        (_utcnow(),),
    )


def _migrate_v8(conn: sqlite3.Connection) -> None:
    """Add v8 schema: model_unavailable_alerts table — surfaces 404s from the
    `api_request_error` hook so the user is notified when a model is removed
    (e.g. a `:free` promo end where hermes-agent does NOT silently re-route).
    Sibling to free_paid_transitions: same family of provider-side changes, but
    the call fails entirely instead of just billing real money.

    One row per (model, provider); repeated 404s bump ``occurrences`` and
    ``last_seen_at`` rather than inserting duplicates.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 8")
    if cur.fetchone() is not None:
        return

    conn.execute("""
        CREATE TABLE IF NOT EXISTS model_unavailable_alerts (
            model           TEXT NOT NULL,
            provider        TEXT NOT NULL DEFAULT '',
            error_code      INTEGER NOT NULL,
            error_message   TEXT,
            first_seen_at   TEXT NOT NULL,
            last_seen_at    TEXT NOT NULL,
            occurrences     INTEGER NOT NULL DEFAULT 1,
            PRIMARY KEY (model, provider)
        )
    """)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_model_unavailable_last_seen"
        " ON model_unavailable_alerts(last_seen_at)"
    )

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (8, ?)",
        (_utcnow(),),
    )


def _migrate_v9(conn: sqlite3.Connection) -> None:
    """Reconcile columns from earlier ALTER-based migrations that may have been
    silently skipped on DBs migrated under the old ``except OperationalError:
    pass`` pattern.

    Background: ``_migrate_v2``/``_v3``/``_v4``/``_v7`` used a blanket
    ``except OperationalError`` around each ALTER and then unconditionally
    wrote the version marker. A transient ``SQLITE_LOCKED`` (cross-process
    contention from concurrent cron jobs on the same DB) would be swallowed,
    the column never added, and the version recorded as applied — wedging the
    DB until manually repaired.

    This migration re-adds any missing column using ``_add_column_if_missing``
    (idempotent). It is safe regardless of the prior state.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 9")
    if cur.fetchone() is not None:
        return

    for table, col, typedef in (
        ("llm_calls", "cache_read_tokens", "INTEGER DEFAULT 0"),
        ("llm_calls", "cache_write_tokens", "INTEGER DEFAULT 0"),
        ("llm_calls", "reasoning_tokens", "INTEGER DEFAULT 0"),
        ("llm_calls", "estimated", "INTEGER DEFAULT 0"),
        ("llm_calls", "provider_assumed", "INTEGER DEFAULT 0"),
        ("runs", "parent_session_id", "TEXT"),
        ("runs", "estimated_llm_calls", "INTEGER DEFAULT 0"),
        ("runs", "sender_id", "TEXT"),
        ("runs", "cache_read_tokens", "INTEGER DEFAULT 0"),
        ("runs", "cache_write_tokens", "INTEGER DEFAULT 0"),
        ("runs", "provider_assumed_calls", "INTEGER DEFAULT 0"),
    ):
        _add_column_if_missing(conn, table, col, typedef)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (9, ?)",
        (_utcnow(),),
    )


def _migrate_v10(conn: sqlite3.Connection) -> None:
    """Add v10 schema: MoA (Mixture-of-Agents) attribution.

    Hermes' MoA is a virtual provider — ``post_api_request`` reports
    ``provider="moa"`` and ``model="<preset>"`` while the usage belongs to the
    preset's aggregator (the acting model). The plugin re-attributes the call to
    the aggregator's real provider/model (see ``moa.py``) and tags the row with
    the preset name so surfaces can flag that reference-model tokens are NOT
    captured (they run through Hermes' auxiliary call_llm path, which fires no
    hooks) and the recorded cost is therefore a lower bound.

    - ``llm_calls.moa_preset``: preset name for a MoA aggregator call; NULL for
      every non-MoA call.
    - ``runs.moa_calls``: per-session counter of MoA aggregator calls.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 10")
    if cur.fetchone() is not None:
        return

    _add_column_if_missing(conn, "llm_calls", "moa_preset", "TEXT")
    _add_column_if_missing(conn, "runs", "moa_calls", "INTEGER DEFAULT 0")

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (10, ?)",
        (_utcnow(),),
    )


def _migrate_v11(conn: sqlite3.Connection) -> None:
    """Add v11 schema: subagent_edges — the persistent parent→child delegation
    tree used to attribute async/nested subagent cost to per_cron_job budgets
    (issue #49).

    child_session_id is the correlation key present in BOTH subagent_start and
    subagent_stop (subagent_stop carries no child_subagent_id). No cost is stored
    here; cost is resolved to the cron root at query time via a recursive CTE in
    spend_by_scope, so there is no double counting against the global tally.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 11")
    if cur.fetchone() is not None:
        return

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS subagent_edges (
            child_session_id   TEXT PRIMARY KEY,
            parent_session_id  TEXT NOT NULL,
            parent_turn_id     TEXT,
            parent_subagent_id TEXT,
            child_subagent_id  TEXT,
            child_role         TEXT,
            started_at         TEXT NOT NULL,
            stopped_at         TEXT,
            child_status       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_subagent_edges_parent
            ON subagent_edges(parent_session_id);
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (11, ?)",
        (_utcnow(),),
    )


def _migrate_v12(conn: sqlite3.Connection) -> None:
    """Add v12 schema: profile on runs (per-profile cost attribution).

    profile is captured from ``ctx.profile_name`` at session start and
    backfilled in ``pre_llm_call`` (first non-null wins). Nullable: pre-v12
    rows and sessions whose profile could not be resolved stay NULL. An index
    supports the per-profile budget scope's ``WHERE profile = ?`` filter
    (mirrors ``idx_runs_sender``)."""
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 12")
    if cur.fetchone() is not None:
        return

    _add_column_if_missing(conn, "runs", "profile", "TEXT")

    conn.execute("CREATE INDEX IF NOT EXISTS idx_runs_profile ON runs(profile)")

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (12, ?)",
        (_utcnow(),),
    )


def _migrate_v13(conn: sqlite3.Connection) -> None:
    """Repair migration: ensure ``subagent_edges`` exists.

    v11 created ``subagent_edges`` but guards on the v11 marker. A DB upgraded
    from a build that numbered a *different* migration as v11 (the per-profile
    branch shipped ``runs.profile`` as v11 before #56 settled subagent_edges on
    v11) has ``version = 11`` applied yet no ``subagent_edges`` table. On such a
    DB ``_migrate_v11`` sees the marker and skips forever, so the table is never
    created and ``record_subagent_start`` / ``spend_by_scope`` silently fail.
    This forward-only pass re-creates the table (identical DDL to v11, ``IF NOT
    EXISTS`` so it is a no-op on clean v11 DBs). See ONBOARDING.md § Schema
    evolution.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 13")
    if cur.fetchone() is not None:
        return

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS subagent_edges (
            child_session_id   TEXT PRIMARY KEY,
            parent_session_id  TEXT NOT NULL,
            parent_turn_id     TEXT,
            parent_subagent_id TEXT,
            child_subagent_id  TEXT,
            child_role         TEXT,
            started_at         TEXT NOT NULL,
            stopped_at         TEXT,
            child_status       TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_subagent_edges_parent
            ON subagent_edges(parent_session_id);
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (13, ?)",
        (_utcnow(),),
    )


def _migrate_v14(conn: sqlite3.Connection) -> None:
    """New table ``pricing_snapshots``: an append-per-change history of the
    tariffs Hermes core resolves for each ``(provider, model)``, with provenance
    (``source`` / ``source_url`` / ``pricing_version`` / ``fetched_at``). Captured
    from ``agent.usage_pricing.get_pricing_entry`` in the ``post_api_request``
    hook (see ``core_pricing.py``). New table only ⇒ ``CREATE TABLE IF NOT
    EXISTS``, no ALTER. See ONBOARDING.md § Core-sourced pricing snapshots.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 14")
    if cur.fetchone() is not None:
        return

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS pricing_snapshots (
            id                            INTEGER PRIMARY KEY AUTOINCREMENT,
            provider                      TEXT NOT NULL,
            model                         TEXT NOT NULL,
            input_cost_per_million        REAL,
            output_cost_per_million       REAL,
            cache_read_cost_per_million   REAL,
            cache_write_cost_per_million  REAL,
            request_cost                  REAL,
            source                        TEXT,
            source_url                    TEXT,
            pricing_version               TEXT,
            fetched_at                    TEXT,
            captured_at                   TEXT NOT NULL,
            base_url                      TEXT,
            api_mode                      TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_pricing_snapshots_model
            ON pricing_snapshots(provider, model, id);
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (14, ?)",
        (_utcnow(),),
    )


def _migrate_v15(conn: sqlite3.Connection) -> None:
    """Add ``pricing_snapshots.resolved_model``: the canonical model name that
    actually produced the tariff when the raw (dated) name did not resolve against
    the core ``/models`` catalog. NULL when the raw name resolved directly. Uses
    ``_add_column_if_missing`` (idempotent; a transient SQLITE_LOCKED re-raises so
    the version is NOT marked applied). See ONBOARDING.md § Core-sourced pricing
    snapshots and § Schema evolution.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 15")
    if cur.fetchone() is not None:
        return

    _add_column_if_missing(conn, "pricing_snapshots", "resolved_model", "TEXT")

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (15, ?)",
        (_utcnow(),),
    )


def _migrate_v16(conn: sqlite3.Connection) -> None:
    """Add standalone-dashboard cache tables.

    Cache payloads live in the same WAL-backed telemetry database as runtime
    writes. This is deliberately a new migration: v6 is already deployed for
    free-paid transitions, so changing it would skip existing installations.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 16")
    if cur.fetchone() is not None:
        return

    conn.executescript("""
        CREATE TABLE IF NOT EXISTS endpoint_payload_cache (
            cache_name   TEXT NOT NULL,
            cache_key    TEXT NOT NULL,
            payload_json TEXT NOT NULL,
            rows_count   INTEGER NOT NULL,
            built_at     TEXT NOT NULL,
            PRIMARY KEY (cache_name, cache_key)
        );
        CREATE INDEX IF NOT EXISTS idx_endpoint_payload_cache_name
            ON endpoint_payload_cache(cache_name, built_at);

        CREATE TABLE IF NOT EXISTS model_efficiency_cache (
            cache_key       TEXT PRIMARY KEY,
            window_hours    INTEGER NOT NULL,
            include_deleted INTEGER NOT NULL,
            limit_n         INTEGER NOT NULL,
            payload_json    TEXT NOT NULL,
            rows_count      INTEGER NOT NULL,
            built_at        TEXT NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_me_cache_window
            ON model_efficiency_cache(window_hours, include_deleted);
    """)

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (16, ?)",
        (_utcnow(),),
    )


def _migrate_v17(conn: sqlite3.Connection) -> None:
    """Data repair: drop known_free_models rows poisoned by issue #89.

    Before the fix, post_api_request recorded any explicitly-priced model whose
    call cost $0 as "known free" — including paid models on zero-token calls.
    ``is_known_free_model`` reads the raw table, so every later paid call to
    such a model queued a false free→paid alert, forever.

    A row is kept only if there is evidence it was genuinely free:
      * provider = ''  — wildcard sentinel written by ``backfill_known_free_models``
        from explicit input=0 AND output=0 pricing; or
      * an ``llm_calls`` row for the same (model, provider) with cost_usd = 0 AND
        tokens > 0 (a real call that consumed tokens at no charge).
    Everything else is deleted, plus the ``free_paid_transitions`` rows for the
    deleted pairs (unless a wildcard row for the model still vouches for it).
    Data-only: no shape change. Idempotent (re-running deletes nothing more).
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 17")
    if cur.fetchone() is not None:
        return

    poisoned = conn.execute(
        """
        SELECT k.model, k.provider FROM known_free_models k
        WHERE k.provider != ''
          AND NOT EXISTS (
              SELECT 1 FROM llm_calls c
              WHERE c.model = k.model
                AND COALESCE(c.provider, '') = k.provider
                AND COALESCE(c.cost_usd, 0) = 0
                AND COALESCE(c.tokens_in, 0) + COALESCE(c.tokens_out, 0) > 0
          )
        """
    ).fetchall()
    for model, provider in poisoned:
        conn.execute(
            "DELETE FROM known_free_models WHERE model = ? AND provider = ?",
            (model, provider),
        )
        conn.execute(
            "DELETE FROM free_paid_transitions WHERE model = ? AND provider = ?"
            " AND NOT EXISTS (SELECT 1 FROM known_free_models WHERE model = ? AND provider = '')",
            (model, provider, model),
        )

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (17, ?)",
        (_utcnow(),),
    )


def _migrate_v18(conn: sqlite3.Connection) -> None:
    """Persist per-call identity, and add the per-attempt failure ledger.

    Identity: ``turn_id`` (``{session_id}:{task_id}:{8hex}``), ``task_id``,
    ``api_request_id`` and ``tool_call_id`` are already on every relevant hook
    payload. They were dropped only because the handlers read the token/cost
    fields and left the rest in ``**_kw``. Storing them makes
    ``llm_calls``/``tool_calls`` groupable per turn with a plain
    ``GROUP BY turn_id`` (no materialized rollup), and lets the existing
    ``subagent_edges.parent_turn_id`` join to the parent's own calls.
    NULL is the honest value for history: rows written before this migration
    have no recorded turn, and the one synthetic tool row the plugin writes
    (the ``subagent_stop`` proxy) has no ``tool_call_id``.

    Ledger: ``llm_call_errors`` is written by the ``api_request_error`` hook for
    every firing — all statuses, retryable or not — one row per failed ATTEMPT
    (no dedupe, N attempts → N rows). It exists because ``llm_calls`` only ever
    saw the success path, and the aggregate ``model_unavailable_alerts`` row
    cannot answer "how many attempts did this call take, and why did each one
    fail". ``error_message`` is bounded to 500 chars by the writer (the column
    IS the bound; see ``record_llm_call_error``).
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 18")
    if cur.fetchone() is not None:
        return

    for col in ("turn_id", "task_id", "api_request_id"):
        _add_column_if_missing(conn, "llm_calls", col, "TEXT")
    for col in ("turn_id", "tool_call_id"):
        _add_column_if_missing(conn, "tool_calls", col, "TEXT")

    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS llm_call_errors (
            id             INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id     TEXT NOT NULL DEFAULT '',
            ts             TEXT NOT NULL,
            turn_id        TEXT,
            task_id        TEXT,
            api_request_id TEXT,
            api_call_count INTEGER,
            model          TEXT,
            provider       TEXT,
            status_code    INTEGER,
            error_type     TEXT,
            error_message  TEXT,
            retry_count    INTEGER,
            max_retries    INTEGER,
            retryable      INTEGER,
            reason         TEXT,
            duration_ms    INTEGER
        );
        CREATE INDEX IF NOT EXISTS idx_llm_call_errors_session
            ON llm_call_errors(session_id, ts);
        -- Turn identity is only useful if the lookups it exists for are indexed:
        -- the per-turn rollup is a GROUP BY llm_calls.turn_id, and
        -- subagent_edges.parent_turn_id joins to llm_calls.turn_id. Without
        -- these two the join falls back to scanning every llm_calls row a
        -- long-lived DB has accumulated. v18 has not shipped, so they cost
        -- nothing to add now.
        CREATE INDEX IF NOT EXISTS idx_llm_turn ON llm_calls(turn_id);
        CREATE INDEX IF NOT EXISTS idx_tool_turn ON tool_calls(turn_id);
    """
    )

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (18, ?)",
        (_utcnow(),),
    )


def _migrate_v19(conn: sqlite3.Connection) -> None:
    """Index ``llm_call_errors(ts)`` for age-based retention and period readers.

    The ledger's only index, ``idx_llm_call_errors_session``, leads with
    ``session_id``, so a filter on ``ts`` alone (the retention DELETE in
    ``prune_llm_call_errors`` and the period-scoped ``/stats`` error readers)
    cannot use it and would scan the whole table. ``IF NOT EXISTS`` keeps the
    migration idempotent across cross-process first-connect races.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 19")
    if cur.fetchone() is not None:
        return

    conn.execute("CREATE INDEX IF NOT EXISTS idx_llm_call_errors_ts ON llm_call_errors(ts)")
    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (19, ?)",
        (_utcnow(),),
    )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _migrate_v20(conn: sqlite3.Connection) -> None:
    """Carry the owning profile on every tool/llm row, not just on `runs`.

    In a SHARED home (``HERMES_TELEMETRY_HOME`` — several profiles pointing at
    one cost centre) `runs.profile` is the only per-profile label, and it is
    only present when ``ctx.profile_name`` reached the plugin. Rows below
    `runs` could not be attributed to a profile at all, so a per-profile query
    over tool/llm traffic had nothing to filter on.

    Storing the profile on each `tool_calls`/`llm_calls` row makes the
    attribution self-describing: every row carries the profile that produced
    it, whatever the session id looks like. Existing rows are backfilled from
    their run where that run carries a profile. Idempotent: the marker is written
    last, so an interrupted run is retried on the next connect.

    Schema version 20, not 19: v19 is the error-ledger ``ts`` index that
    landed on main first.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 20")
    first_run = cur.fetchone() is None

    for table in ("tool_calls", "llm_calls"):
        _add_column_if_missing(conn, table, "profile", "TEXT")

    if first_run:
        # Label existing rows from their run where the run knows the profile.
        for table in ("tool_calls", "llm_calls"):
            conn.execute(
                f"UPDATE {table} SET profile = "
                f"(SELECT r.profile FROM runs r WHERE r.session_id = {table}.session_id) "
                f"WHERE profile IS NULL"
            )

        conn.executescript(
            """
            CREATE INDEX IF NOT EXISTS idx_tool_profile ON tool_calls(profile);
            CREATE INDEX IF NOT EXISTS idx_llm_profile  ON llm_calls(profile);
            """
        )

        conn.execute(
            "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (20, ?)",
            (_utcnow(),),
        )


def _migrate_v21(conn: sqlite3.Connection) -> None:
    """Retire the known_free_models row of an ALREADY-recorded free→paid flip.

    ``is_free_tier_transition(model, provider)`` keeps matching a stored
    ``<model>:free`` row forever, and nothing ever retired that row after the
    flip was recorded.  So for a model that flipped weeks ago the trigger stays
    True on every subsequent paid call, and the notice re-arms in every new
    session (the pending-alert dict is keyed by session_id).  The documented
    contract (ONBOARDING.md: "a one-shot warning ... fires exactly once per
    detection event") was violated for the lifetime of the store.

    The fix has two halves and this migration is the data half: a
    ``free_paid_transitions`` row is the record that the flip was DETECTED, so
    the ``known_free_models`` row that armed it is retired — scoped to the
    EXACT ``(model, provider)`` pair and to rows whose model is the known-free
    variant that matched the paid id:

      * ``(model=basename, provider)`` — the bare-id rename form, where the
        row stored is the paid id itself (``is_known_free_model`` path); or
      * ``(model=basename + ':free', provider)`` — the ``:free`` suffix dropped
        (the live shape: a paid call to ``X`` matched the stored ``X:free``).

    NEVER touched:
      * the ``provider=''`` WILDCARD sentinel — a different row shape written
        by ``backfill_known_free_models``, not the per-provider row that armed
        this flip;
      * a SIBLING provider row for the same model (e.g. ``9router`` next to
        ``custom``) — only the exact provider pair that flipped is cleared;
      * anything whose flip was never persisted (no transition row) — the
        trigger must still arm for a genuinely new or unknown flip.

    Idempotent: a second pass deletes nothing (the rows are gone).  The
    migration deliberately does NOT delete the ``free_paid_transitions`` row
    itself — it is the dashboard history.
    """
    cur = conn.execute("SELECT version FROM schema_version WHERE version = 21")
    if cur.fetchone() is not None:
        return

    # Every persisted flip (exact provider) — pair (model, provider) from the
    # transition table.  The paid id arrived at; the free row that armed it is
    # either the id itself (bare rename) or id + ':free' (suffix dropped).
    flips = conn.execute("SELECT DISTINCT model, provider FROM free_paid_transitions").fetchall()
    for model, provider in flips:
        for candidate in (model, model + ":free"):
            conn.execute(
                "DELETE FROM known_free_models WHERE model = ? AND provider = ?",
                (candidate, provider),
            )

    conn.execute(
        "INSERT OR IGNORE INTO schema_version(version, applied_at) VALUES (21, ?)",
        (_utcnow(),),
    )


def _run_hours_ago_expr(hours: int) -> str:
    return f"datetime('now', '-{hours} hours')"


# ---------------------------------------------------------------------------
# Write API
# ---------------------------------------------------------------------------


def _ensure_run_row(session_id: str, ts: str) -> None:
    """Idempotently ensure a `runs` row exists for ``session_id``.

    `INSERT OR IGNORE` so any existing row (created by `start_run` on the
    happy path) is preserved untouched. The row is opened in `running`
    status with `ts` as `started_at`; subsequent UPDATEs in
    `record_llm_call` / `end_run` populate the rest.

    Called by `record_llm_call` and `end_run` so the `UPDATE WHERE
    session_id = ?` paths never silently no-op for sessions whose
    `on_session_start` hook didn't reach the plugin — see
    hermes-agent `agent/conversation_loop.py:296` (the start hook fires
    "once when a brand-new session is created (not on continuation)").
    """
    _get_conn().execute(
        "INSERT OR IGNORE INTO runs (session_id, started_at, status) VALUES (?, ?, 'running')",
        (session_id, ts),
    )


def start_run(
    session_id: str,
    model: str,
    platform: str,
    cron_job_id: str | None = None,
    parent_session_id: str | None = None,
    profile: str | None = None,
) -> None:
    conn = _get_conn()
    conn.execute(
        """
        INSERT OR IGNORE INTO runs
            (session_id, model, platform, cron_job_id, parent_session_id, profile, started_at, status)
        VALUES (?, ?, ?, ?, ?, ?, ?, 'running')
        """,
        (session_id, model, platform, cron_job_id, parent_session_id, profile, _utcnow()),
    )


def end_run(session_id: str, status: str, ended_at: str | None = None) -> None:
    now = ended_at or _utcnow()
    _ensure_run_row(session_id, now)
    conn = _get_conn()
    conn.execute(
        """
        UPDATE runs
        SET ended_at   = ?,
            status     = ?,
            duration_ms = CAST(
                (julianday(?) - julianday(started_at)) * 86400000 AS INTEGER
            )
        WHERE session_id = ?
        """,
        (now, status, now, session_id),
    )


def record_llm_call(
    session_id: str,
    ts: str,
    model: str,
    provider: str,
    tokens_in: int,
    tokens_out: int,
    cost_usd: float,
    latency_ms: int | None,
    cache_read_tokens: int = 0,
    cache_write_tokens: int = 0,
    reasoning_tokens: int = 0,
    estimated: bool = False,
    provider_assumed: bool = False,
    moa_preset: str | None = None,
    turn_id: str | None = None,
    task_id: str | None = None,
    api_request_id: str | None = None,
    profile: str | None = None,
) -> None:
    conn = _get_conn()
    conn.execute(
        """
        INSERT INTO llm_calls
            (session_id, ts, model, provider, tokens_in, tokens_out, cost_usd, latency_ms,
             cache_read_tokens, cache_write_tokens, reasoning_tokens, estimated,
             provider_assumed, moa_preset, turn_id, task_id, api_request_id, profile)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id,
            ts,
            model,
            provider,
            tokens_in,
            tokens_out,
            cost_usd,
            latency_ms,
            cache_read_tokens,
            cache_write_tokens,
            reasoning_tokens,
            1 if estimated else 0,
            1 if provider_assumed else 0,
            moa_preset,
            turn_id,
            task_id,
            api_request_id,
            profile,
        ),
    )
    _ensure_run_row(session_id, ts)
    conn.execute(
        """
        UPDATE runs
        SET tokens_in         = tokens_in  + ?,
            tokens_out        = tokens_out + ?,
            cache_read_tokens = cache_read_tokens + ?,
            cache_write_tokens = cache_write_tokens + ?,
            cost_usd          = cost_usd   + ?,
            api_calls         = api_calls  + 1,
            model             = COALESCE(model, ?),
            provider          = COALESCE(provider, ?)
        WHERE session_id = ?
        """,
        (
            tokens_in,
            tokens_out,
            cache_read_tokens,
            cache_write_tokens,
            cost_usd,
            model,
            provider,
            session_id,
        ),
    )
    if estimated:
        conn.execute(
            "UPDATE runs SET estimated_llm_calls = estimated_llm_calls + 1 WHERE session_id = ?",
            (session_id,),
        )
    if provider_assumed:
        conn.execute(
            "UPDATE runs SET provider_assumed_calls = provider_assumed_calls + 1 "
            "WHERE session_id = ?",
            (session_id,),
        )
    if moa_preset:
        conn.execute(
            "UPDATE runs SET moa_calls = moa_calls + 1 WHERE session_id = ?",
            (session_id,),
        )


def set_sender(session_id: str, sender_id: str) -> None:
    """Attach a sender_id to a run (first non-null wins). Used for per-sender
    budgets — sender_id is only exposed to the pre_llm_call hook, not at
    session start."""
    if not sender_id:
        return
    conn = _get_conn()
    conn.execute(
        "UPDATE runs SET sender_id = COALESCE(sender_id, ?) WHERE session_id = ?",
        (sender_id, session_id),
    )


def set_profile(session_id: str, profile: str | None) -> None:
    """Attach a profile to a run (first non-null wins). profile is exposed only
    via ctx.profile_name inside hook callbacks, not as a hook kwarg — captured
    at session start and backfilled here for sessions where on_session_start
    did not fire."""
    if not profile:
        return
    conn = _get_conn()
    conn.execute(
        "UPDATE runs SET profile = COALESCE(profile, ?) WHERE session_id = ?",
        (profile, session_id),
    )


def get_run(session_id: str) -> dict[str, Any] | None:
    """Return the run row for a session, or None if not recorded."""
    conn = _get_conn()
    row = conn.execute("SELECT * FROM runs WHERE session_id = ?", (session_id,)).fetchone()
    return dict(row) if row else None


def record_tool_call(
    session_id: str,
    ts: str,
    tool_name: str,
    ok: bool,
    latency_ms: int | None,
    turn_id: str | None = None,
    tool_call_id: str | None = None,
    profile: str | None = None,
) -> None:
    conn = _get_conn()
    conn.execute(
        """
        INSERT INTO tool_calls (session_id, ts, tool_name, ok, latency_ms, turn_id, tool_call_id, profile)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (session_id, ts, tool_name, 1 if ok else 0, latency_ms, turn_id, tool_call_id, profile),
    )
    conn.execute(
        "UPDATE runs SET tool_calls = tool_calls + 1 WHERE session_id = ?",
        (session_id,),
    )


def record_llm_call_error(
    session_id: str,
    ts: str,
    model: str = "",
    provider: str = "",
    status_code: int | None = None,
    error_type: str = "",
    error_message: str = "",
    turn_id: str | None = None,
    task_id: str | None = None,
    api_request_id: str | None = None,
    api_call_count: int | None = None,
    retry_count: int | None = None,
    max_retries: int | None = None,
    retryable: bool | None = None,
    reason: str = "",
    duration_ms: int | None = None,
) -> None:
    """Append one row to the per-attempt failure ledger (schema v18).

    Called from the ``api_request_error`` hook for EVERY firing — any status,
    retryable or not — so a retry storm or a 5xx/timeout/auth failure is
    visible per attempt instead of nowhere at all. Attempt-level by design: no
    dedupe, N attempts → N rows. The aggregate ``model_unavailable_alerts``
    alert is a separate, narrower surface and stays untouched.

    ``retryable=None`` is stored as NULL, not 0 — "the host did not say"
    is not the same answer as "not retryable". ``error_message`` is truncated
    to 500 chars here, at the write boundary, so every caller inherits the
    bound the column advertises.
    """
    conn = _get_conn()
    conn.execute(
        """
        INSERT INTO llm_call_errors
            (session_id, ts, turn_id, task_id, api_request_id, api_call_count, model,
             provider, status_code, error_type, error_message, retry_count, max_retries,
             retryable, reason, duration_ms)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            session_id or "",
            ts,
            turn_id or None,
            task_id or None,
            api_request_id or None,
            api_call_count,
            model,
            provider,
            status_code,
            error_type,
            (error_message or "")[:500],
            retry_count,
            max_retries,
            None if retryable is None else (1 if retryable else 0),
            reason,
            duration_ms,
        ),
    )


DEFAULT_ERROR_RETENTION_DAYS = 30
_ERROR_RETENTION_ENV = "HERMES_TELEMETRY_ERROR_RETENTION_DAYS"


def get_error_retention_days() -> int:
    """Ledger retention in days — the ONE place the policy is resolved.

    Reads ``HERMES_TELEMETRY_ERROR_RETENTION_DAYS``: unset/blank → 30,
    ``0`` → retention disabled (nothing is ever pruned), a positive integer →
    that many days. Anything else (non-integer, negative) falls back to the
    default with a warning rather than raising: a typo in an env var must not
    take the plugin down, and must not silently disable pruning either.
    """
    raw = os.environ.get(_ERROR_RETENTION_ENV)
    if raw is None or not raw.strip():
        return DEFAULT_ERROR_RETENTION_DAYS
    try:
        days = int(raw.strip())
    except ValueError:
        days = -1
    if days < 0:
        logger.warning(
            "invalid %s=%r (want a non-negative integer; 0 disables); using default %d",
            _ERROR_RETENTION_ENV,
            raw,
            DEFAULT_ERROR_RETENTION_DAYS,
        )
        return DEFAULT_ERROR_RETENTION_DAYS
    return days


_PRUNE_BUSY_TIMEOUT_MS = 1000


def prune_llm_call_errors(conn: sqlite3.Connection, days: int) -> int:
    """Delete ledger rows older than ``days`` days; return how many were removed.

    ``days <= 0`` is a no-op returning 0 (retention disabled). ``ts`` is stored
    by the writer as ``datetime.now(timezone.utc).isoformat()``, so the cutoff
    is built with the same call: same ``+00:00`` suffix, and ISO-8601 strings
    in one fixed offset order lexically, which lets ``idx_llm_call_errors_ts``
    (v19) serve the range delete. A single DELETE is atomic; the ledger is
    append-only, so there is nothing to coordinate with concurrent writers.

    The DELETE runs with a short ``busy_timeout`` (``_PRUNE_BUSY_TIMEOUT_MS``)
    instead of the connection's 30s: this is housekeeping called from plugin
    load and a hook thread, so under cross-process contention it must give up
    quickly (``sqlite3.OperationalError``, "database is locked") rather than
    stall them. The per-thread connection is cached and reused by every other
    writer on that thread, so the previous timeout is restored in ``finally``.
    """
    if days <= 0:
        return 0
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    previous = conn.execute("PRAGMA busy_timeout").fetchone()[0]
    conn.execute(f"PRAGMA busy_timeout={_PRUNE_BUSY_TIMEOUT_MS}")
    try:
        return conn.execute("DELETE FROM llm_call_errors WHERE ts < ?", (cutoff,)).rowcount
    finally:
        conn.execute(f"PRAGMA busy_timeout={int(previous)}")


def record_subagent_start(
    child_session_id: str,
    parent_session_id: str,
    parent_turn_id: str | None = None,
    parent_subagent_id: str | None = None,
    child_subagent_id: str | None = None,
    child_role: str | None = None,
    started_at: str | None = None,
) -> None:
    """Record a parent→child delegation edge. Idempotent on child_session_id.

    Fires from the subagent_start hook, which runs synchronously in Hermes'
    _build_child_agent BEFORE async dispatch — so the edge exists before the
    child's first post_api_request and resolution never races the child's events.
    """
    _get_conn().execute(
        """
        INSERT OR IGNORE INTO subagent_edges
            (child_session_id, parent_session_id, parent_turn_id,
             parent_subagent_id, child_subagent_id, child_role, started_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (
            child_session_id,
            parent_session_id,
            parent_turn_id,
            parent_subagent_id,
            child_subagent_id,
            child_role,
            started_at or _utcnow(),
        ),
    )


def record_subagent_stop(
    child_session_id: str,
    parent_session_id: str = "",
    child_status: str | None = None,
    child_role: str | None = None,
    stopped_at: str | None = None,
) -> None:
    """Finalize a delegation edge: set stopped_at + child_status.

    If the edge is missing (subagent_start not seen — rare, since start fires
    synchronously before dispatch), backfill it from the stop kwargs so the
    child's cost still resolves to its parent. child_subagent_id is absent on the
    stop hook, so a backfilled edge has no subagent id.
    """
    conn = _get_conn()
    now = stopped_at or _utcnow()
    cur = conn.execute(
        """
        UPDATE subagent_edges
        SET stopped_at   = ?,
            child_status = ?,
            child_role   = COALESCE(child_role, ?)
        WHERE child_session_id = ?
        """,
        (now, child_status, child_role, child_session_id),
    )
    if cur.rowcount == 0 and parent_session_id:
        conn.execute(
            """
            INSERT OR IGNORE INTO subagent_edges
                (child_session_id, parent_session_id, child_role,
                 started_at, stopped_at, child_status)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (child_session_id, parent_session_id, child_role, now, now, child_status),
        )


# ---------------------------------------------------------------------------
# Read API (used by stats.py)
# ---------------------------------------------------------------------------


def _build_where_clause(
    window_hours: int | None = None, date_from: str | None = None, date_to: str | None = None
) -> tuple[str, list]:
    """Build WHERE clause for date filtering.

    Priority: explicit date_from/date_to > window_hours > default (24h)
    Returns (where_sql, params)
    """
    where_parts = []
    params = []

    if date_from is not None:
        where_parts.append("started_at >= ?")
        params.append(date_from)
        if date_to is not None:
            where_parts.append("started_at < ?")
            params.append(date_to)
    elif window_hours is not None:
        where_parts.append(f"started_at >= {_run_hours_ago_expr(window_hours)}")
    else:
        # Default to last 24h
        where_parts.append(f"started_at >= {_run_hours_ago_expr(24)}")

    return (" AND ".join(where_parts), params)


def _build_where_clause_ts(
    window_hours: int | None = None, date_from: str | None = None, date_to: str | None = None
) -> tuple[str, list]:
    """Build WHERE clause for date filtering on llm_calls.ts column."""
    where_parts = []
    params = []

    if date_from is not None:
        where_parts.append("ts >= ?")
        params.append(date_from)
        if date_to is not None:
            where_parts.append("ts < ?")
            params.append(date_to)
    elif window_hours is not None:
        where_parts.append(f"ts >= {_run_hours_ago_expr(window_hours)}")
    else:
        where_parts.append(f"ts >= {_run_hours_ago_expr(24)}")

    return (" AND ".join(where_parts), params)


def _build_tools_where(
    window_hours: int | None = None, date_from: str | None = None, date_to: str | None = None
) -> tuple[str, list]:
    """Build WHERE clause for tool_calls JOIN runs query."""
    where_parts = []
    params = []

    if date_from is not None:
        where_parts.append("r.started_at >= ?")
        params.append(date_from)
        if date_to is not None:
            where_parts.append("r.started_at < ?")
            params.append(date_to)
    elif window_hours is not None:
        where_parts.append(f"r.started_at >= {_run_hours_ago_expr(window_hours)}")
    else:
        where_parts.append(f"r.started_at >= {_run_hours_ago_expr(24)}")

    return (" AND ".join(where_parts), params)


def _profile_where(profile: str | None, col: str) -> tuple[str, list]:
    """Return (sql_fragment, params) filtering a run by its profile.

    ``profile`` None means no filter. The sentinel ``"-"`` selects runs whose
    profile is NULL (unattributed). Any other value filters ``col = value``.
    ``col`` is the (optionally qualified) profile column reference, e.g.
    ``"profile"`` or ``"r.profile"``.
    """
    if profile is None:
        return ("", [])
    if profile == "-":
        return (f"{col} IS NULL", [])
    return (f"{col} = ?", [profile])


def _profile_subquery(profile: str | None) -> tuple[str, list]:
    """Return (sql_fragment, params) restricting llm_calls to one profile.

    llm_calls carries no profile column; it joins to runs on session_id. The
    fragment is ``session_id IN (SELECT session_id FROM runs WHERE ...)`` so
    the caller's SELECT needs no join and no column qualification.
    """
    if profile is None:
        return ("", [])
    if profile == "-":
        return ("session_id IN (SELECT session_id FROM runs WHERE profile IS NULL)", [])
    return ("session_id IN (SELECT session_id FROM runs WHERE profile = ?)", [profile])


def stats_summary(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    conn = _get_conn()
    where_sql, params = _build_where_clause(window_hours, date_from, date_to)
    where_sql_ts, params_ts = _build_where_clause_ts(window_hours, date_from, date_to)
    tools_where, tools_params = _build_tools_where(window_hours, date_from, date_to)

    # Profile filter: direct on `runs.profile`; a session_id subquery on
    # llm_calls (which has no profile column); r.profile on the tool_calls
    # query that already joins runs.
    prof_frag, prof_params = _profile_where(profile, "profile")
    prof_sub, prof_sub_params = _profile_subquery(profile)
    prof_frag_r, prof_params_r = _profile_where(profile, "r.profile")

    runs_where = f"{where_sql} AND {prof_frag}" if prof_frag else where_sql
    runs_row = conn.execute(
        f"""
        SELECT
            COUNT(*)                                           AS total_runs,
            SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END)   AS ok_runs,
            SUM(CASE WHEN status != 'ok'
                      AND status != 'running' THEN 1 ELSE 0 END) AS failed_runs,
            SUM(tokens_in)                                    AS tokens_in,
            SUM(tokens_out)                                   AS tokens_out,
            ROUND(SUM(cost_usd), 6)                           AS cost_usd,
            AVG(duration_ms)                                  AS avg_duration_ms,
            SUM(tool_calls)                                   AS tool_calls,
            SUM(estimated_llm_calls)                          AS estimated_llm_calls,
            SUM(moa_calls)                                    AS moa_calls
        FROM runs
        WHERE {runs_where}
        """,
        [*params, *prof_params],
    ).fetchone()

    llm_where = f"{where_sql_ts} AND {prof_sub}" if prof_sub else where_sql_ts
    llm_row = conn.execute(
        f"""
        SELECT
            COUNT(*)        AS api_calls,
            AVG(latency_ms) AS avg_latency_ms
        FROM llm_calls
        WHERE {llm_where}
        """,
        [*params_ts, *prof_sub_params],
    ).fetchone()

    tools_where_full = f"{tools_where} AND {prof_frag_r}" if prof_frag_r else tools_where
    top_tools = conn.execute(
        f"""
        SELECT tool_name,
               COUNT(*) AS calls,
               SUM(CASE WHEN ok = 0 THEN 1 ELSE 0 END) AS failures,
               AVG(latency_ms) AS avg_ms
        FROM tool_calls tc
        JOIN runs r ON tc.session_id = r.session_id
        WHERE {tools_where_full}
        GROUP BY tool_name
        ORDER BY calls DESC
        LIMIT 10
        """,
        [*tools_params, *prof_params_r],
    ).fetchall()

    result = dict(runs_row)
    result.update(dict(llm_row))
    result["top_tools"] = [dict(t) for t in top_tools]
    result["window_hours"] = window_hours
    result["date_from"] = date_from
    result["date_to"] = date_to
    result["profile"] = profile
    # Parent-child attribution is not yet populated (see ONBOARDING.md)
    result["parent_links_available"] = False
    return result


def cost_by_job(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    conn = _get_conn()
    where_sql, params = _build_where_clause(window_hours, date_from, date_to)
    prof_frag, prof_params = _profile_where(profile, "profile")
    if where_sql:
        where_sql = f"WHERE cron_job_id IS NOT NULL AND {where_sql}"
    else:
        where_sql = "WHERE cron_job_id IS NOT NULL"
    if prof_frag:
        where_sql += f" AND {prof_frag}"
    params = [*params, *prof_params]

    rows = conn.execute(
        f"""
        SELECT
            cron_job_id,
            COUNT(*)                                           AS runs,
            SUM(CASE WHEN status = 'ok' THEN 1 ELSE 0 END)   AS ok_runs,
            SUM(CASE WHEN status = 'error' THEN 1 ELSE 0 END) AS failed_runs,
            SUM(tokens_in)                                    AS tokens_in,
            SUM(tokens_out)                                   AS tokens_out,
            ROUND(SUM(cost_usd), 6)                           AS cost_usd,
            AVG(duration_ms)                                  AS avg_duration_ms,
            MAX(started_at)                                   AS last_run
        FROM runs
        {where_sql}
        GROUP BY cron_job_id
        ORDER BY cost_usd DESC
        """,
        params,
    ).fetchall()
    return [dict(r) for r in rows]


def recent_runs(
    limit: int = 20,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    window_hours: int | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    conn = _get_conn()
    where_sql, params = _build_where_clause(window_hours, date_from, date_to)
    prof_frag, prof_params = _profile_where(profile, "profile")
    if prof_frag:
        where_sql = f"{where_sql} AND {prof_frag}" if where_sql else prof_frag
        params = [*params, *prof_params]

    query = """
        SELECT session_id, platform, cron_job_id, sender_id, model, provider,
               started_at, ended_at, status,
               tokens_in, tokens_out, cost_usd, duration_ms,
               api_calls, tool_calls,
               parent_session_id, estimated_llm_calls
        FROM runs
    """
    if where_sql:
        query += f" WHERE {where_sql}"
    query += " ORDER BY started_at DESC LIMIT ?"
    params.append(limit)

    rows = conn.execute(query, params).fetchall()
    return [dict(r) for r in rows]


# ---------------------------------------------------------------------------
# Budget support (used by budget.py)
# ---------------------------------------------------------------------------


def daily_spend_series(
    scope: str,
    scope_id: str,
    days: int,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Return total USD cost per calendar day for the last `days` days (UTC).

    Used by the burn-rate forecast to learn a recent spend rate. Each day is
    represented by exactly one row with key ``day`` (``YYYY-MM-DD``) and
    ``cost_usd`` (float). Days with no recorded spend are included with
    ``cost_usd == 0.0`` so the moving average is not biased by gaps in the
    data. ``now`` is injectable for deterministic tests.
    """
    if now is None:
        now = datetime.now(timezone.utc)

    conn = _get_conn()
    where = []
    params: list[Any] = []
    if scope == "cron_job":
        where.append("cron_job_id = ?")
        params.append(scope_id)
    elif scope == "sender":
        where.append("sender_id = ?")
        params.append(scope_id)
    where_sql = (" AND " + " AND ".join(where)) if where else ""

    # start = beginning (UTC midnight) of (days-1) days ago, i.e. inclusive window
    start = (now - timedelta(days=days - 1)).replace(hour=0, minute=0, second=0, microsecond=0)
    start_iso = start.isoformat()
    rows = conn.execute(
        f"""
        SELECT substr(started_at, 1, 10) AS day,
               COALESCE(SUM(cost_usd), 0.0) AS cost_usd
        FROM runs
        WHERE started_at >= ?{where_sql}
        GROUP BY day
        """,
        [start_iso, *params],
    ).fetchall()

    by_day = {r["day"]: float(r["cost_usd"] or 0.0) for r in rows}

    series: list[dict[str, Any]] = []
    for i in range(days):
        d = (start + timedelta(days=i)).strftime("%Y-%m-%d")
        series.append({"day": d, "cost_usd": by_day.get(d, 0.0)})
    return series


def spend_by_scope(scope: str, scope_id: str, since_iso: str) -> dict[str, Any]:
    """Aggregate spend for a budget scope since an ISO-8601 UTC timestamp.

    scope ∈ {"global", "cron_job", "sender", "profile"}. For "global", scope_id
    is ignored. Returns spent_usd plus an estimated_pct so callers can tell
    when a verdict rests on estimated (usage=None) rows.
    """
    conn = _get_conn()
    if scope == "cron_job":
        # Attribute the whole delegation subtree to the cron job: seed from the
        # cron root session(s), walk down subagent_edges to every descendant, and
        # sum cost over root + descendants. This pulls in async and nested
        # subagent spend that lands under child session_ids with cron_job_id NULL.
        # The "global" branch below sums ALL runs, so the same cost rows are only
        # regrouped here — no double counting. UNION (not UNION ALL) guards cycles.
        row = conn.execute(
            """
            WITH RECURSIVE tree(session_id) AS (
                SELECT session_id FROM runs WHERE cron_job_id = ?
                UNION
                SELECT e.child_session_id
                FROM subagent_edges e
                JOIN tree t ON e.parent_session_id = t.session_id
            )
            SELECT COALESCE(SUM(r.cost_usd), 0.0)          AS spent_usd,
                   COALESCE(SUM(r.estimated_llm_calls), 0) AS estimated_calls,
                   COALESCE(SUM(r.api_calls), 0)           AS total_calls
            FROM runs r
            JOIN tree ON r.session_id = tree.session_id
            WHERE r.started_at >= ?
            """,
            (scope_id, since_iso),
        ).fetchone()
    else:
        where = ["started_at >= ?"]
        params: list[Any] = [since_iso]
        if scope == "sender":
            where.append("sender_id = ?")
            params.append(scope_id)
        elif scope == "profile":
            where.append("profile = ?")
            params.append(scope_id)
        # "global": no extra filter
        row = conn.execute(
            f"""
            SELECT COALESCE(SUM(cost_usd), 0.0)            AS spent_usd,
                   COALESCE(SUM(estimated_llm_calls), 0)   AS estimated_calls,
                   COALESCE(SUM(api_calls), 0)             AS total_calls
            FROM runs
            WHERE {" AND ".join(where)}
            """,
            params,
        ).fetchone()

    spent = float(row["spent_usd"] or 0.0)
    est = int(row["estimated_calls"] or 0)
    tot = int(row["total_calls"] or 0)
    return {
        "spent_usd": spent,
        "estimated_calls": est,
        "total_calls": tot,
        "estimated_pct": (est / tot) if tot else 0.0,
    }


def unattributed_child_cost(since_iso: str, profile: str | None = None) -> dict[str, Any]:
    """Query-time diagnostic (no stored state): cost of child sessions whose
    immediate parent has no runs row, so the child cannot roll up to a real
    root. Near-zero in practice because subagent_start records the edge before
    the child runs; a non-zero value signals delegation edges we failed to
    record (e.g. subagent_start handler error). Surfaced in /stats.

    ``profile`` restricts to children of one profile (same semantics as
    ``_profile_where`` on the child's ``runs`` row).
    """
    conn = _get_conn()
    prof_frag, prof_params = _profile_where(profile, "r.profile")
    prof_sql = f" AND {prof_frag}" if prof_frag else ""
    row = conn.execute(
        f"""
        SELECT COALESCE(SUM(r.cost_usd), 0.0) AS unattributed_usd,
               COUNT(*)                       AS edges
        FROM subagent_edges e
        JOIN runs r ON r.session_id = e.child_session_id
        LEFT JOIN runs p ON p.session_id = e.parent_session_id
        WHERE r.started_at >= ? AND p.session_id IS NULL{prof_sql}
        """,
        (since_iso, *prof_params),
    ).fetchone()
    return {
        "unattributed_usd": float(row["unattributed_usd"] or 0.0),
        "edges": int(row["edges"] or 0),
    }


def try_budget_alert(
    scope: str,
    scope_id: str,
    window: str,
    period_key: str,
    level: str,
    spent_usd: float,
    limit_usd: float,
) -> bool:
    """Record a budget alert idempotently. Returns True only the FIRST time a
    given (scope, scope_id, window, period_key, level) tuple is seen — this is
    the anti-spam guarantee so soft/hard/pause notices fire once per window."""
    conn = _get_conn()
    cur = conn.execute(
        """
        INSERT OR IGNORE INTO budget_alerts
            (scope, scope_id, window, period_key, level, fired_at, spent_usd, limit_usd)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (scope, scope_id or "", window, period_key, level, _utcnow(), spent_usd, limit_usd),
    )
    return cur.rowcount > 0


def list_cron_job_ids(since_iso: str) -> list[str]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT DISTINCT cron_job_id FROM runs WHERE cron_job_id IS NOT NULL AND started_at >= ?",
        (since_iso,),
    ).fetchall()
    return [r["cron_job_id"] for r in rows]


def list_sender_ids(since_iso: str) -> list[str]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT DISTINCT sender_id FROM runs "
        "WHERE sender_id IS NOT NULL AND sender_id != '' AND started_at >= ?",
        (since_iso,),
    ).fetchall()
    return [r["sender_id"] for r in rows]


def list_profile_ids(since_iso: str) -> list[str]:
    conn = _get_conn()
    rows = conn.execute(
        "SELECT DISTINCT profile FROM runs "
        "WHERE profile IS NOT NULL AND profile != '' AND started_at >= ?",
        (since_iso,),
    ).fetchall()
    return [r["profile"] for r in rows]


def list_recalculable_llm_calls() -> list[dict[str, Any]]:
    """Return llm_calls rows that carried an explicit price at record time.

    ``estimated = 0 AND provider_assumed = 0`` is the filter for rows whose
    ``cost_usd`` came from a real price (not a token-shape estimate, not a
    best-effort assumed rate). These are the only rows it is safe to recompute
    against the current ``pricing.yaml`` after a ``pricing drift --apply``
    corrected a rate (issue #83): rewriting the cost of an estimated or assumed
    row would replace a deliberately-flagged approximation with a guess.
    """
    conn = _get_conn()
    rows = conn.execute(
        """
        SELECT id, session_id, model, provider,
               tokens_in, tokens_out, cache_read_tokens, cache_write_tokens,
               reasoning_tokens, cost_usd
        FROM llm_calls
        WHERE estimated = 0 AND provider_assumed = 0
        ORDER BY id
        """
    ).fetchall()
    return [dict(r) for r in rows]


def set_llm_call_cost(call_id: int, cost_usd: float) -> None:
    """Overwrite ``cost_usd`` for a single ``llm_calls`` row (issue #83 recalc)."""
    conn = _get_conn()
    conn.execute("UPDATE llm_calls SET cost_usd = ? WHERE id = ?", (cost_usd, call_id))


def refresh_run_cost(session_id: str) -> float:
    """Recompute ``runs.cost_usd`` as the sum of its ``llm_calls.cost_usd``.

    ``runs.cost_usd`` is otherwise only ever incremented alongside each
    ``record_llm_call``, so re-summing keeps it consistent after a recalc
    rewrites individual row costs (issue #83). Returns the new total.
    """
    conn = _get_conn()
    new_total = conn.execute(
        "SELECT COALESCE(SUM(cost_usd), 0.0) FROM llm_calls WHERE session_id = ?",
        (session_id,),
    ).fetchone()[0]
    conn.execute("UPDATE runs SET cost_usd = ? WHERE session_id = ?", (new_total, session_id))
    return new_total


def stats_by_provider(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """Per-provider breakdown for /stats providers.

    Returns one row per provider seen in llm_calls within the window:
      provider, total_calls, real_calls, estimated_calls, estimated_pct,
      provider_assumed_calls, provider_assumed_pct, cost_usd

    ``profile`` restricts the result to llm_calls whose run is tagged with that
    profile (``"-"`` selects runs with a NULL profile).
    """
    conn = _get_conn()
    where_sql, params = _build_where_clause_ts(window_hours, date_from, date_to)
    prof_sub, prof_sub_params = _profile_subquery(profile)
    where = f"{where_sql} AND {prof_sub}" if prof_sub else where_sql

    rows = conn.execute(
        f"""
        SELECT
            COALESCE(provider, '(unknown)') AS provider,
            COUNT(*)                                            AS total_calls,
            SUM(CASE WHEN estimated = 0 THEN 1 ELSE 0 END)    AS real_calls,
            SUM(CASE WHEN estimated = 1 THEN 1 ELSE 0 END)    AS estimated_calls,
            SUM(CASE WHEN provider_assumed = 1 THEN 1 ELSE 0 END) AS provider_assumed_calls,
            ROUND(SUM(cost_usd), 6)                            AS cost_usd,
            COALESCE(SUM(tokens_in), 0)                        AS tokens_in,
            COALESCE(SUM(tokens_out), 0)                       AS tokens_out,
            COALESCE(SUM(cache_read_tokens), 0)                AS cache_read_tokens,
            COALESCE(SUM(cache_write_tokens), 0)               AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0)                 AS reasoning_tokens
        FROM llm_calls
        WHERE {where}
        GROUP BY COALESCE(provider, '(unknown)')
        ORDER BY cost_usd DESC
        """,
        [*params, *prof_sub_params],
    ).fetchall()
    result = []
    for r in rows:
        row = dict(r)
        total = row.get("total_calls") or 0
        est = row.get("estimated_calls") or 0
        assumed = row.get("provider_assumed_calls") or 0
        row["estimated_pct"] = (est / total) if total else 0.0
        row["provider_assumed_pct"] = (assumed / total) if total else 0.0
        result.append(row)
    return result


def llm_error_rate(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> dict[str, Any]:
    """Failed-attempt count and error rate for the selected period.

    ``errors`` counts ``llm_call_errors`` rows (one per failed ATTEMPT, so a
    call retried 3 times before succeeding contributes 3 errors and 1 success);
    ``successes`` counts ``llm_calls`` rows. ``error_rate`` is
    ``errors / (errors + successes)`` — 0.0 when both are zero. Both tables are
    windowed and profile-filtered through the same helpers as the other
    ``/stats`` readers so the numerator and denominator always cover the same
    period.
    """
    conn = _get_conn()
    where_sql, params = _build_where_clause_ts(window_hours, date_from, date_to)
    prof_sub, prof_sub_params = _profile_subquery(profile)
    where = f"{where_sql} AND {prof_sub}" if prof_sub else where_sql
    args = [*params, *prof_sub_params]
    errors = conn.execute(f"SELECT COUNT(*) FROM llm_call_errors WHERE {where}", args).fetchone()[0]
    successes = conn.execute(f"SELECT COUNT(*) FROM llm_calls WHERE {where}", args).fetchone()[0]
    attempts = errors + successes
    return {
        "errors": errors,
        "successes": successes,
        "error_rate": (errors / attempts) if attempts else 0.0,
    }


def stats_errors(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Failure-ledger breakdowns for /stats errors.

    Returns ``{"by_type": [...], "by_model": [...]}``:
      by_type  — one row per (error_type, status_code): count, last_seen
      by_model — one row per (provider, model): count, last_seen

    ``last_seen`` is the newest ``ts`` string in the group. Both lists are
    ordered busiest first. Empty provider/model strings (the writer stores
    ``''`` when the payload omits them) are shown as ``(unknown)``.
    """
    conn = _get_conn()
    where_sql, params = _build_where_clause_ts(window_hours, date_from, date_to)
    prof_sub, prof_sub_params = _profile_subquery(profile)
    where = f"{where_sql} AND {prof_sub}" if prof_sub else where_sql
    args = [*params, *prof_sub_params]

    by_type = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(error_type, ''), '(unknown)') AS error_type,
               status_code,
               COUNT(*)  AS count,
               MAX(ts)   AS last_seen
        FROM llm_call_errors
        WHERE {where}
        GROUP BY 1, status_code
        ORDER BY count DESC, last_seen DESC
        """,
        args,
    ).fetchall()
    by_model = conn.execute(
        f"""
        SELECT COALESCE(NULLIF(provider, ''), '(unknown)') AS provider,
               COALESCE(NULLIF(model, ''), '(unknown)')    AS model,
               COUNT(*)  AS count,
               MAX(ts)   AS last_seen
        FROM llm_call_errors
        WHERE {where}
        GROUP BY 1, 2
        ORDER BY count DESC, last_seen DESC
        """,
        args,
    ).fetchall()
    return {"by_type": [dict(r) for r in by_type], "by_model": [dict(r) for r in by_model]}


def stats_by_model(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """Per-model breakdown within each provider, for /stats models.

    Returns one row per (provider, model) seen in llm_calls within the window:
      provider, model, total_calls, real_calls, estimated_calls, estimated_pct,
      provider_assumed_calls, provider_assumed_pct, cost_usd

    ``profile`` restricts the result to llm_calls whose run is tagged with that
    profile (``"-"`` selects runs with a NULL profile).

    Ordered by provider (asc) then call count (desc) so each provider's busiest
    models surface first — this is the view that exposes dated models costing
    $0.00 separately, without dropping to raw SQL.
    """
    conn = _get_conn()
    where_sql, params = _build_where_clause_ts(window_hours, date_from, date_to)
    prof_sub, prof_sub_params = _profile_subquery(profile)
    where = f"{where_sql} AND {prof_sub}" if prof_sub else where_sql

    rows = conn.execute(
        f"""
        SELECT
            COALESCE(provider, '(unknown)') AS provider,
            COALESCE(model, '(unknown)')    AS model,
            COUNT(*)                                          AS total_calls,
            SUM(CASE WHEN estimated = 0 THEN 1 ELSE 0 END)   AS real_calls,
            SUM(CASE WHEN estimated = 1 THEN 1 ELSE 0 END)   AS estimated_calls,
            SUM(CASE WHEN provider_assumed = 1 THEN 1 ELSE 0 END) AS provider_assumed_calls,
            ROUND(SUM(cost_usd), 6)                           AS cost_usd,
            COALESCE(SUM(tokens_in), 0)                       AS tokens_in,
            COALESCE(SUM(tokens_out), 0)                      AS tokens_out,
            COALESCE(SUM(cache_read_tokens), 0)               AS cache_read_tokens,
            COALESCE(SUM(cache_write_tokens), 0)              AS cache_write_tokens,
            COALESCE(SUM(reasoning_tokens), 0)                AS reasoning_tokens
        FROM llm_calls
        WHERE {where}
        GROUP BY COALESCE(provider, '(unknown)'), COALESCE(model, '(unknown)')
        ORDER BY provider ASC, total_calls DESC
        """,
        [*params, *prof_sub_params],
    ).fetchall()
    result = []
    for r in rows:
        row = dict(r)
        total = row.get("total_calls") or 0
        est = row.get("estimated_calls") or 0
        assumed = row.get("provider_assumed_calls") or 0
        row["estimated_pct"] = (est / total) if total else 0.0
        row["provider_assumed_pct"] = (assumed / total) if total else 0.0
        result.append(row)
    return result


def efficiency_runs(
    window_hours: int | None = None,
    *,
    date_from: str | None = None,
    date_to: str | None = None,
    profile: str | None = None,
) -> list[dict[str, Any]]:
    """Return per-session efficiency scores (0-100) based on token productivity.

    Efficiency Score formula:
        base = 40
        output_contribution = MIN(60, (tokens_out / MAX(tokens_in, 1)) * 40)
        error_penalty = CASE status:
            'error' → 30, 'interrupted' → 10, else 0
        turn_penalty = MIN(30, api_calls * 1.5)
        score = MAX(0, MIN(100, base + output_contribution - error_penalty - turn_penalty))

    Returns sessions ordered by score (highest efficiency first).
    Scores are computed in Python after the SQL query.
    """
    conn = _get_conn()
    where_sql, params = _build_where_clause(window_hours, date_from, date_to)
    prof_frag, prof_params = _profile_where(profile, "profile")
    runs_where = f"{where_sql} AND {prof_frag}" if prof_frag else where_sql

    rows = conn.execute(
        f"""
        SELECT
            session_id,
            COALESCE(cron_job_id, '')         AS cron_job_id,
            COALESCE(status, 'running')        AS status,
            COALESCE(tokens_in, 0)             AS tokens_in,
            COALESCE(tokens_out, 0)            AS tokens_out,
            COALESCE(api_calls, 0)             AS api_calls,
            ROUND(COALESCE(cost_usd, 0.0), 6)  AS cost_usd,
            started_at
        FROM runs
        WHERE {runs_where}
          AND status != 'running'
        ORDER BY started_at DESC
        LIMIT 100
        """,
        [*params, *prof_params],
    ).fetchall()

    result = []
    for r in rows:
        tokens_in = r["tokens_in"]
        tokens_out = r["tokens_out"]
        api_calls = r["api_calls"]
        status = r["status"]

        # Output contribution: up to 60 points from token productivity
        output_ratio = tokens_out / tokens_in if tokens_in > 0 else 0.0
        output_contribution = min(60.0, output_ratio * 40.0)

        # Error penalty. The only non-"running" run statuses the plugin ever
        # writes are 'ok', 'error', and 'interrupted' (see __init__.py session
        # end); 'error' is the real failure status, so it carries the heavy
        # penalty. ('failed'/'cancelled' are subagent child_status values, not
        # run statuses, and never reach this query.)
        error_penalty = {
            "error": 30,
            "interrupted": 10,
        }.get(status, 0)

        # Turn penalty: each API call costs 1.5 points, max 30
        turn_penalty = min(30.0, api_calls * 1.5)

        score = 40.0 + output_contribution - error_penalty - turn_penalty
        score = max(0.0, min(100.0, score))

        result.append(
            {
                "session_id": r["session_id"],
                "cron_job_id": r["cron_job_id"],
                "status": status,
                "tokens_in": tokens_in,
                "tokens_out": tokens_out,
                "api_calls": api_calls,
                "cost_usd": r["cost_usd"],
                "efficiency_score": round(score, 1),
                "started_at": r["started_at"],
            }
        )

    # Sort by efficiency score descending
    result.sort(key=lambda x: x["efficiency_score"], reverse=True)
    return result


def close_thread_conn() -> None:
    """Close this thread's connection — call on clean thread exit if needed."""
    conn = getattr(_local, "conn", None)
    if conn:
        with contextlib.suppress(Exception):
            conn.close()
        _local.conn = None


# ---------------------------------------------------------------------------
# Estimated-price awareness (for budget degradation)
# ---------------------------------------------------------------------------
def estimated_price_share(scope: str, scope_id: str, since_iso: str) -> float:
    """Return the fraction of API calls since `since_iso` that used models
    marked with _estimated_price in pricing.yaml.

    This lets the budget engine degrade hard verdicts to soft when spend
    includes models without fixed pricing (e.g. OpenRouter auto-routing).
    For "cron_job", this resolves the same delegation subtree as
    spend_by_scope (root cron session + all subagent_edges descendants), so a
    delegated child's estimated-price usage still degrades the parent job's
    verdict.

    Returns 0.0–1.0.
    """
    pricing_file = _get_db_path().parent / "pricing.yaml"
    if not pricing_file.exists():
        return 0.0
    try:
        import yaml

        cfg = yaml.safe_load(pricing_file.read_text()) or {}
        est_models = set(cfg.get("_meta", {}).get("estimated_price_models", []))
    except Exception:
        return 0.0
    if not est_models:
        return 0.0

    placeholders = ", ".join(f"'{m}'" for m in est_models)
    conn = _get_conn()
    if scope == "cron_job":
        row = conn.execute(
            f"""
            WITH RECURSIVE tree(session_id) AS (
                SELECT session_id FROM runs WHERE cron_job_id = ?
                UNION
                SELECT e.child_session_id
                FROM subagent_edges e
                JOIN tree t ON e.parent_session_id = t.session_id
            )
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN l.model IN ({placeholders}) THEN 1 ELSE 0 END) AS est_calls
            FROM llm_calls l
            JOIN runs r ON l.session_id = r.session_id
            JOIN tree ON r.session_id = tree.session_id
            WHERE r.started_at >= ?
            """,
            (scope_id, since_iso),
        ).fetchone()
    else:
        where = ["r.started_at >= ?"]
        params: list[Any] = [since_iso]
        if scope == "sender":
            where.append("r.sender_id = ?")
            params.append(scope_id)
        elif scope == "profile":
            where.append("r.profile = ?")
            params.append(scope_id)

        row = conn.execute(
            f"""
            SELECT
                COUNT(*) AS total,
                SUM(CASE WHEN l.model IN ({placeholders}) THEN 1 ELSE 0 END) AS est_calls
            FROM llm_calls l
            JOIN runs r ON l.session_id = r.session_id
            WHERE {" AND ".join(where)}
            """,
            params,
        ).fetchone()

    total = row["total"] or 0
    est = row["est_calls"] or 0
    return est / total if total else 0.0


# ---------------------------------------------------------------------------
# Free→paid model tracking (issue #16)
# ---------------------------------------------------------------------------
def record_free_model(model: str, provider: str = "") -> None:
    """Persist a (model, provider) pair as known-free.

    Called whenever a call resolves to cost==0 with explicit pricing (not an
    unknown model). Subsequent calls to the same pair that cost >0 trigger the
    free→paid alert. INSERT OR IGNORE so we never overwrite first_seen_at.
    """
    conn = _get_conn()
    conn.execute(
        "INSERT OR IGNORE INTO known_free_models(model, provider, first_seen_at) VALUES (?, ?, ?)",
        (model, provider, _utcnow()),
    )


def is_known_free_model(model: str, provider: str = "") -> bool:
    """Return True if this (model, provider) pair was previously seen at $0.

    Also matches rows with provider='' (wildcard sentinel written by
    backfill_known_free_models for pre-v5 installs that had no per-provider rows).
    """
    conn = _get_conn()
    row = conn.execute(
        "SELECT 1 FROM known_free_models WHERE model = ? AND (provider = ? OR provider = '')",
        (model, provider),
    ).fetchone()
    return row is not None


def is_free_tier_transition(model: str, provider: str = "") -> bool:
    """Return True if *model* looks like the paid successor of a known-free
    ``:free`` variant — i.e. a provider dropped the ``:free`` suffix (or renamed
    the promo id to its paid base) and started charging.

    Two ways a stored ``X:free`` row matches an incoming paid ``model``:
      1. Exact: ``model + ":free"`` is a known-free row — the bare-id rename,
         e.g. ``nvidia/nemotron-3-ultra`` ← ``nvidia/nemotron-3-ultra:free``.
      2. Prefix: a stored ``<base>:free`` whose ``<base>`` is a prefix of
         ``model`` at a token boundary — the suffixed paid id, e.g.
         ``nvidia/nemotron-3-ultra-550b-a55b`` ← ``nvidia/nemotron-3-ultra:free``.

    Matches the same provider or the wildcard ``provider=''`` backfill sentinel.
    """
    conn = _get_conn()
    # Check 1: incoming model is exactly a stored "<model>:free".
    row = conn.execute(
        "SELECT 1 FROM known_free_models WHERE model = ? AND (provider = ? OR provider = '')",
        (model + ":free", provider),
    ).fetchone()
    if row is not None:
        return True
    # Check 2: a stored "<base>:free" whose <base> is a prefix of model. Require
    # the char after <base> to be a separator so "…-3-ultra" matches the
    # "…-3-ultra-550b" variant but never an unrelated "…-3-ultraX" model.
    rows = conn.execute(
        "SELECT model FROM known_free_models"
        " WHERE (provider = ? OR provider = '') AND model LIKE '%:free'",
        (provider,),
    ).fetchall()
    for (free_model,) in rows:
        base = free_model[: -len(":free")]
        if base and model.startswith(base) and model[len(base) : len(base) + 1] in "-:/_":
            return True
    return False


_FREE_PAID_KNOWN_FREE_PROVIDERS_SQL = (
    "DELETE FROM known_free_models WHERE model = ? AND provider = ?"
)


def record_free_paid_transition(
    model: str,
    provider: str,
    session_id: str | None,
    first_paid_cost_usd: float,
) -> bool:
    """Persist the first time *model* (previously seen at $0) was charged.

    INSERT OR IGNORE — one row per (model, provider). ``first_free_seen_at`` is
    looked up from ``known_free_models`` so the dashboard can show how long
    the model was free before flipping.

    One-shot contract (ONBOARDING.md): the notice fires exactly once per
    detection event.  ``is_free_tier_transition()`` keeps matching the stored
    ``<model>:free`` row FOREVER, so the same row that armed the flip would
    re-arm it on every later paid call / every new session.  Retire it HERE,
    in the same transaction as the transition insert, scoped to the EXACT
    ``(model, provider)`` pair that flipped:

      * never the ``provider=''`` wildcard sentinel (a different row shape —
        written by ``backfill_known_free_models``, not the per-provider row
        that armed this flip);
      * never a sibling provider row for the same model (a store can hold the
        same ``:free`` id under two providers, e.g. ``9router`` next to
        ``custom``);
      * only the candidate row(s) that could have armed THIS pair — the paid
        id itself (bare rename) or ``id + ':free'`` (suffix dropped, the live
        shape), and only a row of the exact provider.

    Returns True only when THIS call inserted the transition row — i.e. it is
    the one detection event that should arm the notice.  Re-runs of the same
    paid model return False (INSERT OR IGNORE is a no-op; the DELETE is too):
    the pair stays one-shot and idempotent.
    """
    conn = _get_conn()
    seen = conn.execute(
        "SELECT first_seen_at FROM known_free_models"
        " WHERE model = ? AND (provider = ? OR provider = '')"
        " ORDER BY provider DESC LIMIT 1",
        (model, provider),
    ).fetchone()
    first_free_seen_at = seen[0] if seen else None
    now = _utcnow()
    conn.execute("BEGIN IMMEDIATE")
    try:
        cur = conn.execute(
            "INSERT OR IGNORE INTO free_paid_transitions"
            "(model, provider, detected_at, session_id, first_paid_cost_usd, first_free_seen_at)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            (model, provider, now, session_id, first_paid_cost_usd, first_free_seen_at),
        )
        is_new_flip = cur.rowcount > 0
        for candidate in (model, model + ":free"):
            conn.execute(
                _FREE_PAID_KNOWN_FREE_PROVIDERS_SQL,
                (candidate, provider),
            )
        conn.execute("COMMIT")
    except Exception:
        conn.execute("ROLLBACK")
        raise
    return is_new_flip


# ---------------------------------------------------------------------------
# Model-unavailable alerts (issue #43)
# Sibling of free_paid_transitions: same family of provider-side changes
# (deprecation / promo end) but the call fails with 404 instead of billing.
# ---------------------------------------------------------------------------
def record_model_unavailable(
    model: str,
    provider: str,
    error_code: int,
    error_message: str | None = None,
) -> None:
    """Upsert a model-unavailable alert row.

    First time a (model, provider) returns 404: insert a new row with
    ``occurrences=1`` and ``first_seen_at == last_seen_at``.
    Subsequent 404s for the same pair: bump ``occurrences`` and refresh
    ``last_seen_at`` / ``error_message`` (latest message wins) without
    overwriting ``first_seen_at``.
    """
    now = _utcnow()
    conn = _get_conn()
    conn.execute(
        """
        INSERT INTO model_unavailable_alerts
            (model, provider, error_code, error_message,
             first_seen_at, last_seen_at, occurrences)
        VALUES (?, ?, ?, ?, ?, ?, 1)
        ON CONFLICT(model, provider) DO UPDATE SET
            last_seen_at  = excluded.last_seen_at,
            error_code    = excluded.error_code,
            error_message = excluded.error_message,
            occurrences   = model_unavailable_alerts.occurrences + 1
        """,
        (model, provider, error_code, error_message, now, now),
    )


def get_model_unavailable(model: str, provider: str = "") -> dict | None:
    """Return the current alert row for (model, provider), or None."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT model, provider, error_code, error_message,"
        " first_seen_at, last_seen_at, occurrences"
        " FROM model_unavailable_alerts"
        " WHERE model = ? AND provider = ?",
        (model, provider),
    ).fetchone()
    return dict(row) if row else None


def recent_model_unavailable(window_hours: int = 72) -> list[dict]:
    """Return model-unavailable alerts whose *last_seen_at* falls within the
    last *window_hours*. ``window_hours <= 0`` returns the full history.
    Newest (most-recently-seen) first.
    """
    conn = _get_conn()
    if window_hours and window_hours > 0:
        rows = conn.execute(
            "SELECT model, provider, error_code, error_message,"
            " first_seen_at, last_seen_at, occurrences"
            " FROM model_unavailable_alerts"
            f" WHERE last_seen_at >= {_run_hours_ago_expr(window_hours)}"
            " ORDER BY last_seen_at DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT model, provider, error_code, error_message,"
            " first_seen_at, last_seen_at, occurrences"
            " FROM model_unavailable_alerts"
            " ORDER BY last_seen_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def recent_free_paid_transitions(window_hours: int = 72) -> list[dict]:
    """Return free→paid transitions detected within the last *window_hours*.

    ``window_hours <= 0`` returns the full history. Newest first.
    """
    conn = _get_conn()
    if window_hours and window_hours > 0:
        rows = conn.execute(
            "SELECT model, provider, detected_at, session_id,"
            " first_paid_cost_usd, first_free_seen_at"
            " FROM free_paid_transitions"
            f" WHERE detected_at >= {_run_hours_ago_expr(window_hours)}"
            " ORDER BY detected_at DESC"
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT model, provider, detected_at, session_id,"
            " first_paid_cost_usd, first_free_seen_at"
            " FROM free_paid_transitions"
            " ORDER BY detected_at DESC"
        ).fetchall()
    return [dict(r) for r in rows]


def backfill_known_free_models(models: list) -> int:
    """Insert known-free models with provider='' (wildcard) for backward compat.

    Called once at plugin load for models that were explicitly $0 before the
    known_free_models table existed. INSERT OR IGNORE never overwrites real rows
    (rows with a specific provider take precedence and are unaffected).
    Returns the count of rows actually inserted.
    """
    conn = _get_conn()
    now = _utcnow()
    inserted = 0
    for model in models:
        cur = conn.execute(
            "INSERT OR IGNORE INTO known_free_models(model, provider, first_seen_at)"
            " VALUES (?, '', ?)",
            (model, now),
        )
        inserted += cur.rowcount
    return inserted


# ---------------------------------------------------------------------------
# Pricing snapshots (v14): auditable per-(provider, model) tariff history
# captured from Hermes core (agent.usage_pricing) via the post_api_request hook.
# Append-per-change: a new row lands only when the tariff/version/source changed.
# ---------------------------------------------------------------------------
_PRICING_SNAPSHOT_RATE_FIELDS = (
    "input_cost_per_million",
    "output_cost_per_million",
    "cache_read_cost_per_million",
    "cache_write_cost_per_million",
    "request_cost",
)


def get_latest_pricing_snapshot(provider: str, model: str) -> dict | None:
    """Return the most recent pricing snapshot row for (provider, model), or None."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT id, provider, model,"
        " input_cost_per_million, output_cost_per_million,"
        " cache_read_cost_per_million, cache_write_cost_per_million, request_cost,"
        " source, source_url, pricing_version, fetched_at, captured_at, base_url, api_mode,"
        " resolved_model"
        " FROM pricing_snapshots"
        " WHERE provider = ? AND model = ?"
        " ORDER BY id DESC LIMIT 1",
        (provider, model),
    ).fetchone()
    return dict(row) if row else None


def list_latest_pricing_snapshots() -> list[dict]:
    """Return the most recent pricing_snapshots row for every (provider, model)
    pair, ordered by (provider, model). Latest = highest id per pair.

    Unlike get_latest_pricing_snapshot (single pair), this powers pricing-drift
    which must diff every captured tariff against pricing.yaml at once.
    """
    conn = _get_conn()
    rows = conn.execute(
        "SELECT ps.id, ps.provider, ps.model,"
        " ps.input_cost_per_million, ps.output_cost_per_million,"
        " ps.cache_read_cost_per_million, ps.cache_write_cost_per_million, ps.request_cost,"
        " ps.source, ps.source_url, ps.pricing_version, ps.fetched_at, ps.captured_at,"
        " ps.base_url, ps.api_mode, ps.resolved_model"
        " FROM pricing_snapshots ps"
        " JOIN ("
        "   SELECT provider, model, MAX(id) AS max_id FROM pricing_snapshots"
        "   GROUP BY provider, model"
        " ) latest ON ps.id = latest.max_id"
        " ORDER BY ps.provider, ps.model"
    ).fetchall()
    return [dict(r) for r in rows]


def _pricing_snapshot_changed(
    latest: dict | None, snap: dict, resolved_model: str | None = None
) -> bool:
    """True if `snap` is a tariff change vs the latest stored row.

    Change = any rate field flips None↔value or differs by > 1e-9, OR
    ``pricing_version`` differs, OR ``source`` differs, OR ``resolved_model``
    differs (the canonical name the tariff was resolved under; each including a
    None↔value flip). Context-only fields (``base_url``, ``api_mode``,
    ``source_url``, ``fetched_at``) never trigger a new row.
    """
    if latest is None:
        return True
    for field in _PRICING_SNAPSHOT_RATE_FIELDS:
        old = latest.get(field)
        new = snap.get(field)
        if (old is None) != (new is None):
            return True
        if old is not None and new is not None and abs(float(old) - float(new)) > 1e-9:
            return True
    if latest.get("pricing_version") != snap.get("pricing_version"):
        return True
    if latest.get("source") != snap.get("source"):
        return True
    return latest.get("resolved_model") != resolved_model


def record_pricing_snapshot(
    provider: str,
    model: str,
    snap: dict,
    base_url: str = "",
    api_mode: str = "",
    resolved_model: str | None = None,
) -> bool:
    """Append a pricing snapshot row for (provider, model) if it differs from the
    latest stored row (or none exists). Returns True iff a row was written.

    `snap` is the dict from ``core_pricing.resolve()``: the five rate floats plus
    ``source`` / ``source_url`` / ``pricing_version`` / ``fetched_at`` (any None).

    ``resolved_model`` is the canonical model name the tariff was resolved under
    when the raw (dated) name did not resolve directly, or ``None`` when it
    resolved directly. Unlike ``base_url`` / ``api_mode`` it participates in
    change detection (a differing ``resolved_model`` writes a new row).
    """
    # Concurrency note (accepted tradeoff): this is a check-then-insert, not
    # atomic. Under WAL with parallel cron processes two callers can both read
    # the same latest row, both conclude "changed", and both insert — yielding
    # duplicate *identical* consecutive rows. Benign for an append-only audit
    # history: no change is ever lost and get_latest_pricing_snapshot still
    # returns correct content. We deliberately do NOT wrap this in a
    # BEGIN IMMEDIATE transaction — holding a write lock across the SELECT would
    # add contention in exactly the cron-concurrency path we care about, a worse
    # tradeoff than a rare duplicate row. The per-process capture throttle in
    # post_api_request already makes same-process duplication a non-issue.
    latest = get_latest_pricing_snapshot(provider, model)
    if not _pricing_snapshot_changed(latest, snap, resolved_model):
        return False
    conn = _get_conn()
    conn.execute(
        "INSERT INTO pricing_snapshots"
        " (provider, model, input_cost_per_million, output_cost_per_million,"
        "  cache_read_cost_per_million, cache_write_cost_per_million, request_cost,"
        "  source, source_url, pricing_version, fetched_at, captured_at, base_url, api_mode,"
        "  resolved_model)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
        (
            provider,
            model,
            snap.get("input_cost_per_million"),
            snap.get("output_cost_per_million"),
            snap.get("cache_read_cost_per_million"),
            snap.get("cache_write_cost_per_million"),
            snap.get("request_cost"),
            snap.get("source"),
            snap.get("source_url"),
            snap.get("pricing_version"),
            snap.get("fetched_at"),
            _utcnow(),
            base_url,
            api_mode,
            resolved_model,
        ),
    )
    return True


def count_distinct_llm_models() -> int:
    """Number of distinct (provider, model) pairs in llm_calls with a non-empty model."""
    conn = _get_conn()
    row = conn.execute(
        "SELECT COUNT(*) FROM ("
        " SELECT DISTINCT provider, model FROM llm_calls"
        " WHERE model IS NOT NULL AND model != ''"
        ")"
    ).fetchone()
    return int(row[0])


def models_needing_pricing_snapshot() -> list[tuple[str, str]]:
    """Distinct (provider, model) pairs seen in llm_calls (non-empty model) that
    have NO pricing_snapshots row yet, ordered by (provider, model).

    Uses ``IS`` for the provider match so a NULL/'' provider compares NULL-safely.
    Backfill idempotency (skipping already-captured pairs) is enforced HERE, at the
    query layer — that is why the plain ``provider = ?`` reads in
    ``get_latest_pricing_snapshot`` / ``record_pricing_snapshot`` are safe for the
    backfill path.
    """
    conn = _get_conn()
    rows = conn.execute(
        "SELECT DISTINCT lc.provider, lc.model FROM llm_calls lc"
        " WHERE lc.model IS NOT NULL AND lc.model != ''"
        " AND NOT EXISTS ("
        "   SELECT 1 FROM pricing_snapshots ps"
        "   WHERE ps.provider IS lc.provider AND ps.model = lc.model"
        " )"
        " ORDER BY lc.provider, lc.model"
    ).fetchall()
    return [(r[0], r[1]) for r in rows]
