"""Free→paid one-shot contract: the notice fires ONCE per detection event.

The plugin documents a one-shot notice (ONBOARDING.md: "a one-shot warning …
fires exactly once per detection event (pop-on-consume)").  The implementation
used to violate it for the lifetime of a store: `is_free_tier_transition()`
keeps matching the stored `<model>:free` row forever, and the pending-alert
dict is keyed by session_id — so a model that flipped weeks ago re-armed the
notice in every new session.

Two halves make the contract hold:

  * `record_free_paid_transition()` returns True ONLY for the call that inserts
    the transition row, and in the same transaction retires the exact
    (model, provider) `known_free_models` row that armed the trigger;
  * `_migrate_v21` retires the row for flips that were ALREADY recorded before
    the fix landed.

These tests drive the real `post_api_request` hook through a stub PluginContext
(no network, no live store) and cover: the regression (one notice, not one per
session), the control (a genuinely NEW flip still arms exactly once), the scope
control (sibling provider row + provider='' wildcards untouched), and
idempotency.
"""

from __future__ import annotations

import importlib.util
import os
from pathlib import Path

import pytest

_ROOT = Path(__file__).parent.parent
_spec = importlib.util.spec_from_file_location(
    "hermes_telemetry._init_module", str(_ROOT / "__init__.py")
)
_init_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_init_mod)


@pytest.fixture(autouse=True)
def isolated_db():
    """Reset the per-thread connection between tests (same pattern as test_db).

    conftest.py isolates HERMES_HOME to a fresh per-test tmp dir; the cached
    connection is module state and must be dropped or a later test would write
    through a connection still pointed at an earlier test's DB.
    """
    import hermes_telemetry.db as db_mod

    db_mod._local.conn = None
    yield
    if getattr(db_mod._local, "conn", None):
        db_mod._local.conn.close()
        db_mod._local.conn = None


# A paid model id that resolves through _DEFAULT_PRICING (0.15 in / 0.60 out)
# so a call with real tokens costs > 0 — the free→paid branch requires it.
PAID_MODEL = "deepseek-chat"
PROVIDER = "custom"
FREE_ID = PAID_MODEL + ":free"


class _MockPluginContext:
    """Minimal PluginContext: records hooks so tests can fire the real callbacks."""

    def __init__(self):
        self.hooks: dict = {}

    def register_hook(self, name, fn):
        self.hooks[name] = fn

    def register_command(self, name, fn, description="", args_hint=""):
        pass

    def register_cli_command(self, name, **_kw):
        pass

    def fire(self, hook_name, **kwargs):
        fn = self.hooks.get(hook_name)
        return fn(**kwargs) if fn else None


def _register(monkeypatch):
    """register() the real plugin offline; return the ctx to fire hooks on."""
    import sys

    import hermes_telemetry.budget as budget_mod

    tele = Path(os.environ["HERMES_HOME"]) / "telemetry"
    tele.mkdir(parents=True, exist_ok=True)
    (tele / ".pricing_refresh").touch()
    monkeypatch.setenv("HERMES_TELEMETRY_NO_SETUP", "1")
    monkeypatch.setattr(_init_mod, "_try_pricing_refresh", lambda log: None)
    monkeypatch.setattr(budget_mod, "start_budget_watcher", lambda: None)
    monkeypatch.setattr(_init_mod, "__package__", "hermes_telemetry")
    monkeypatch.setitem(sys.modules, _init_mod.__name__, _init_mod)
    _init_mod._pending_free_paid_alerts.clear()
    ctx = _MockPluginContext()
    _init_mod.register(ctx)
    return ctx


def _paid_call(ctx, session_id, model=PAID_MODEL, provider=PROVIDER):
    """One post_api_request with real tokens (cost > 0 for PAID_MODEL)."""
    ctx.fire(
        "post_api_request",
        session_id=session_id,
        platform="cli",
        model=model,
        provider=provider,
        response_model=model,
        api_call_count=1,
        api_duration=0.5,
        finish_reason="stop",
        usage={
            "input_tokens": 1000,
            "output_tokens": 200,
            "cache_read_tokens": 0,
            "cache_write_tokens": 0,
            "reasoning_tokens": 0,
        },
        assistant_content_chars=20,
        assistant_tool_call_count=0,
    )


def _pre_llm_call(ctx, session_id):
    """Run pre_llm_call and return the injected context block (or None)."""
    out = ctx.fire("pre_llm_call", session_id=session_id, sender_id="")
    if isinstance(out, dict):
        return out.get("context")
    return out


def _known_free_rows():
    import hermes_telemetry.db as tdb

    return {
        (r[0], r[1])
        for r in tdb._get_conn().execute("SELECT model, provider FROM known_free_models")
    }


def _seed_free(model=FREE_ID, provider=PROVIDER):
    import hermes_telemetry.db as tdb

    tdb.record_free_model(model, provider)


def _transitions():
    import hermes_telemetry.db as tdb

    return [
        tuple(r)
        for r in tdb._get_conn().execute(
            "SELECT model, provider FROM free_paid_transitions ORDER BY model, provider"
        )
    ]


# ---------------------------------------------------------------------------
# 1. Regression: one notice per flip, NOT one per session
# ---------------------------------------------------------------------------


def test_second_session_does_not_rearm_the_free_paid_notice(monkeypatch):
    """AC1: a `:free` row + a paid call + a SECOND session ⇒ no re-arm.

    Before the fix the second session re-armed because the known_free row
    survived the first detection (trigger stayed True) and the pending dict was
    keyed by session_id.
    """
    ctx = _register(monkeypatch)
    _seed_free()

    # First session: the flip is detected, the notice is armed once.
    _paid_call(ctx, "sess-first")
    first_ctx = _pre_llm_call(ctx, "sess-first")
    assert first_ctx is not None and "previously $0.00" in first_ctx

    # Second, brand-new session: same paid model — must NOT re-arm.  (This is
    # the regression: before the fix the trigger stayed True and the
    # session-keyed pending dict armed THIS session all over again.)
    assert _pre_llm_call(ctx, "sess-second") is None
    _paid_call(ctx, "sess-second")
    assert _pre_llm_call(ctx, "sess-second") is None

    # The trigger must be gone: the known_free row was retired at flip time.
    import hermes_telemetry.db as tdb

    assert not tdb.is_free_tier_transition(PAID_MODEL, PROVIDER)
    assert (FREE_ID, PROVIDER) not in _known_free_rows()

    # Still exactly one transition row (the first, INSERT OR IGNORE preserved).
    assert _transitions() == [(PAID_MODEL, PROVIDER)]


def test_first_session_arms_at_most_once(monkeypatch):
    """A second paid call in the SAME session must not re-arm either."""
    ctx = _register(monkeypatch)
    _seed_free()
    _paid_call(ctx, "sess-a")
    assert _pre_llm_call(ctx, "sess-a") is not None
    _paid_call(ctx, "sess-a")
    assert _pre_llm_call(ctx, "sess-a") is None


# ---------------------------------------------------------------------------
# 2. Control: a genuinely NEW flip still arms exactly once
# ---------------------------------------------------------------------------


def test_new_flip_still_arms_exactly_once(monkeypatch):
    """AC2: an UNRECORDED flip arms the alert exactly once (the feature works)."""
    ctx = _register(monkeypatch)
    # No transition recorded yet — a fresh `:free` row is the only seed.
    _seed_free(model="deepseek-reasoner:free", provider=PROVIDER)
    assert _transitions() == []

    # Before any paid call the trigger is armed for this pair.
    import hermes_telemetry.db as tdb

    assert tdb.is_free_tier_transition("deepseek-reasoner", PROVIDER)

    _paid_call(ctx, "sess-new", model="deepseek-reasoner")
    out = _pre_llm_call(ctx, "sess-new")
    assert out is not None and "previously $0.00" in out

    # The record was made and the trigger disarmed in the same transaction.
    assert _transitions() == [("deepseek-reasoner", PROVIDER)]
    assert not tdb.is_free_tier_transition("deepseek-reasoner", PROVIDER)

    # A second session does not re-arm.
    assert _pre_llm_call(ctx, "sess-new-2") is None
    _paid_call(ctx, "sess-new-2", model="deepseek-reasoner")
    assert _pre_llm_call(ctx, "sess-new-2") is None


# ---------------------------------------------------------------------------
# 3. Scope control: sibling provider row + provider='' wildcards untouched
# ---------------------------------------------------------------------------


def test_sibling_provider_row_survives_the_cleanup(monkeypatch):
    """AC3: the `9router` sibling of a flipped (model, custom) row is untouched.

    The live store holds the same `:free` id under two providers; flipping
    `custom` must not clear the `9router` row.
    """
    ctx = _register(monkeypatch)
    _seed_free(model=FREE_ID, provider=PROVIDER)  # custom: the one that flips
    _seed_free(model=FREE_ID, provider="9router")  # sibling: must survive

    _paid_call(ctx, "sess-sib", provider=PROVIDER)

    rows = _known_free_rows()
    assert (FREE_ID, "9router") in rows
    assert (FREE_ID, PROVIDER) not in rows


def test_wildcard_sentinel_is_never_touched(monkeypatch):
    """AC3: the provider='' wildcard sentinel rows are untouched."""
    import hermes_telemetry.db as tdb

    ctx = _register(monkeypatch)
    # A wildcard sentinel row (written by backfill_known_free_models).
    tdb.backfill_known_free_models([FREE_ID])
    assert (FREE_ID, "") in _known_free_rows()

    _seed_free(model=FREE_ID, provider=PROVIDER)
    _paid_call(ctx, "sess-wild", provider=PROVIDER)

    assert (FREE_ID, "") in _known_free_rows()
    assert (FREE_ID, PROVIDER) not in _known_free_rows()


# ---------------------------------------------------------------------------
# 4. Idempotency: the cleanup is safe on an already-clean store
# ---------------------------------------------------------------------------


def test_cleanup_is_idempotent_on_a_clean_store(monkeypatch):
    """AC4: re-running record_free_paid_transition on an already-flipped pair
    changes nothing (no new transition, no error) — and a store that never
    flipped stays clean."""
    import hermes_telemetry.db as tdb

    ctx = _register(monkeypatch)
    _seed_free()
    _paid_call(ctx, "sess-idem")
    assert _transitions() == [(PAID_MODEL, PROVIDER)]

    # Re-record the same flip: INSERT OR IGNORE no-op, DELETE is a no-op,
    # and the return value says "not new".
    again = tdb.record_free_paid_transition(PAID_MODEL, PROVIDER, "sess-idem-2", 0.25)
    assert again is False
    assert _transitions() == [(PAID_MODEL, PROVIDER)]

    # A second paid call with no known_free row left: the branch is not taken
    # at all (no error, no row).
    _paid_call(ctx, "sess-idem-3")
    assert _transitions() == [(PAID_MODEL, PROVIDER)]


def test_record_returns_true_only_for_the_first_flip(monkeypatch):
    """The bool return IS the one-shot gate: True once, then False forever."""
    import hermes_telemetry.db as tdb

    _register(monkeypatch)
    _seed_free()
    first = tdb.record_free_paid_transition(PAID_MODEL, PROVIDER, "s1", 0.5)
    assert first is True
    second = tdb.record_free_paid_transition(PAID_MODEL, PROVIDER, "s2", 0.5)
    assert second is False


# ---------------------------------------------------------------------------
# 5. Migration v21: retires the row for an ALREADY-recorded flip
# ---------------------------------------------------------------------------


def test_migrate_v21_retires_already_recorded_flip(monkeypatch):
    """A store whose flip was recorded before the fix still carries the stale
    known_free row; _migrate_v21 must retire it, without touching siblings or
    wildcards, and must be idempotent."""
    import hermes_telemetry.db as tdb

    conn = tdb._get_conn()
    now = "2026-01-01T00:00:00Z"
    # Force a pre-v21 state: roll the marker back and re-seed the stale rows.
    conn.execute("DELETE FROM schema_version WHERE version = 21")
    conn.execute("DELETE FROM known_free_models")
    conn.execute("DELETE FROM free_paid_transitions")
    for model, provider in [
        (FREE_ID, PROVIDER),  # the stale row that armed a recorded flip -> retire
        (PAID_MODEL, PROVIDER),  # bare-id rename form, also recorded -> retire
        (FREE_ID, "9router"),  # sibling provider -> keep
        (FREE_ID, ""),  # wildcard sentinel -> keep
        ("other:x" + ":free", "custom"),  # unrelated -> keep
    ]:
        conn.execute(
            "INSERT INTO known_free_models(model, provider, first_seen_at) VALUES (?, ?, ?)",
            (model, provider, now),
        )
    conn.execute(
        "INSERT INTO free_paid_transitions(model, provider, detected_at, first_paid_cost_usd)"
        " VALUES (?, ?, ?, 0.5)",
        (PAID_MODEL, PROVIDER, now),
    )

    tdb._ensure_schema(conn)

    kept = _known_free_rows()
    assert (FREE_ID, PROVIDER) not in kept
    assert (PAID_MODEL, PROVIDER) not in kept
    assert (FREE_ID, "9router") in kept
    assert (FREE_ID, "") in kept
    assert ("other:x" + ":free", "custom") in kept
    assert conn.execute("SELECT 1 FROM schema_version WHERE version = 21").fetchone()

    # Idempotent: a second pass changes nothing.
    before = (
        conn.execute("SELECT COUNT(*) FROM known_free_models").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM free_paid_transitions").fetchone()[0],
    )
    tdb._ensure_schema(conn)
    after = (
        conn.execute("SELECT COUNT(*) FROM known_free_models").fetchone()[0],
        conn.execute("SELECT COUNT(*) FROM free_paid_transitions").fetchone()[0],
    )
    assert before == after
