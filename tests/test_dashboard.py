"""Tests for dashboard/serve.py CLI parsing, API helpers, and bind-warning behaviour."""

from __future__ import annotations

import importlib.util
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

import hermes_telemetry.db as db
import pytest

# The dashboard ships as a standalone script at dashboard/serve.py — not under
# the hermes_telemetry package — so import it by file path.
_SERVE_PATH = Path(__file__).resolve().parents[1] / "dashboard" / "serve.py"


@pytest.fixture
def serve_module(tmp_path):
    spec = importlib.util.spec_from_file_location("dashboard_serve", _SERVE_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules["dashboard_serve"] = module
    spec.loader.exec_module(module)
    cron_root = tmp_path / "cron"
    cron_root.mkdir()
    module.CRON_JOBS_PATH = cron_root / "jobs.json"
    module.CRON_OUTPUT_DIR = cron_root / "output"
    module.CRON_OUTPUT_DIR.mkdir()
    yield module
    sys.modules.pop("dashboard_serve", None)


@pytest.fixture(autouse=True)
def isolated_dashboard_db():
    db._local.conn = None
    yield
    conn = getattr(db._local, "conn", None)
    if conn:
        conn.close()
        db._local.conn = None


def _seed_state_db(path: Path, rows: list[tuple[float, str, str]]):
    conn = sqlite3.connect(path)
    conn.execute(
        """
        CREATE TABLE messages (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            session_id INTEGER,
            role TEXT,
            content TEXT,
            tool_call_id TEXT,
            tool_calls TEXT,
            tool_name TEXT,
            timestamp REAL,
            token_count INTEGER,
            finish_reason TEXT,
            reasoning TEXT,
            reasoning_content TEXT
        )
        """
    )
    conn.executemany(
        "INSERT INTO messages (timestamp, role, content) VALUES (?, ?, ?)",
        rows,
    )
    conn.commit()
    conn.close()


def _seed_cron_history(serve_module, jobs: list[dict], output_runs: list[tuple[str, str]]):
    serve_module.CRON_JOBS_PATH.write_text(json.dumps({"jobs": jobs}))
    for job_id, ts in output_runs:
        job_dir = serve_module.CRON_OUTPUT_DIR / job_id
        job_dir.mkdir(parents=True, exist_ok=True)
        (job_dir / f"{ts}.md").write_text("ok\n")


# ---------------------------------------------------------------------------
# _parse_args
# ---------------------------------------------------------------------------


def test_parse_args_defaults(serve_module):
    host, port = serve_module._parse_args([])
    assert host == "127.0.0.1"
    assert port == 8765


def test_parse_args_custom_port_flag(serve_module):
    host, port = serve_module._parse_args(["--port", "9090"])
    assert host == "127.0.0.1"
    assert port == 9090


def test_parse_args_custom_host_flag(serve_module):
    host, port = serve_module._parse_args(["--host", "0.0.0.0"])
    assert host == "0.0.0.0"
    assert port == 8765


def test_parse_args_host_and_port(serve_module):
    host, port = serve_module._parse_args(["--host", "192.168.1.42", "--port", "9999"])
    assert host == "192.168.1.42"
    assert port == 9999


def test_parse_args_positional_port_back_compat(serve_module):
    """Original usage `serve.py 9090` must keep working."""
    host, port = serve_module._parse_args(["9090"])
    assert host == "127.0.0.1"
    assert port == 9090


def test_parse_args_named_port_wins_over_positional(serve_module):
    """If a user passes both forms, --port takes precedence."""
    host, port = serve_module._parse_args(["--port", "5000", "8765"])
    assert port == 5000


# ---------------------------------------------------------------------------
# _warn_if_exposed
# ---------------------------------------------------------------------------


def test_warn_if_exposed_quiet_for_loopback(serve_module, capsys, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="hermes_telemetry.dashboard"):
        serve_module._warn_if_exposed("127.0.0.1")
        serve_module._warn_if_exposed("localhost")
        serve_module._warn_if_exposed("::1")
    captured = capsys.readouterr()
    assert captured.err == ""
    assert not [r for r in caplog.records if r.levelno >= logging.WARNING]


def test_warn_if_exposed_warns_for_wildcard(serve_module, capsys, caplog):
    import logging

    with caplog.at_level(logging.WARNING, logger="hermes_telemetry.dashboard"):
        serve_module._warn_if_exposed("0.0.0.0")
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert "NO" in captured.err and "authentication" in captured.err
    assert any(r.levelno >= logging.WARNING for r in caplog.records)


def test_warn_if_exposed_warns_for_specific_lan_ip(serve_module, capsys):
    """Binding to a specific non-loopback IP still warrants the warning."""
    serve_module._warn_if_exposed("192.168.1.42")
    captured = capsys.readouterr()
    assert "WARNING" in captured.err
    assert "192.168.1.42" in captured.err


# ---------------------------------------------------------------------------
# API helpers
# ---------------------------------------------------------------------------


def test_api_requests_filters_by_tool_and_status(serve_module):
    now = db._utcnow()
    db.start_run("sess-ok", model="m1", platform="cli")
    db.record_llm_call("sess-ok", now, "m1", "openrouter", 100, 50, 0.01, 120)
    db.record_tool_call("sess-ok", now, "read_file", True, 20)
    db.end_run("sess-ok", "ok")

    db.start_run("sess-error", model="m2", platform="telegram")
    db.record_llm_call(
        "sess-error", now, "m2", "anthropic", 200, 80, 0.02, 300, reasoning_tokens=15
    )
    db.record_tool_call("sess-error", now, "terminal", False, 900)
    db.end_run("sess-error", "error")

    data = serve_module.api_requests(
        limit=20,
        window_hours=24,
        status="error",
        tool_name="terminal",
        include_deleted=True,
    )
    assert data["total_requests"] == 1
    row = data["rows"][0]
    assert row["session_id"] == "sess-error"
    assert row["provider"] == "anthropic"
    assert row["reasoning_tokens"] == 15


def test_api_request_detail_returns_session_context(serve_module):
    now = db._utcnow()
    db.start_run("sess-detail", model="m1", platform="cli")
    db.record_llm_call("sess-detail", now, "m1", "openrouter", 100, 20, 0.01, 111)
    db.record_llm_call(
        "sess-detail", now, "m1", "openrouter", 120, 40, 0.02, 222, cache_read_tokens=30
    )
    db.record_tool_call("sess-detail", now, "read_file", True, 44)
    db.end_run("sess-detail", "ok")

    req_id = db._get_conn().execute("SELECT MAX(id) FROM llm_calls").fetchone()[0]
    detail = serve_module.api_request_detail(req_id)
    assert detail["request"]["session_id"] == "sess-detail"
    assert detail["session_totals"]["api_calls"] == 2
    assert len(detail["sibling_requests"]) == 2
    assert detail["session_tools"][0]["tool_name"] == "read_file"


def test_api_tool_analytics_and_error_center(serve_module):
    now = db._utcnow()
    db.start_run("sess-a", model="m1", platform="cli")
    db.record_llm_call("sess-a", now, "m1", "openrouter", 100, 20, 0.01, 111)
    db.record_tool_call("sess-a", now, "read_file", True, 44)
    db.end_run("sess-a", "ok")

    db.start_run("sess-b", model="m2", platform="discord")
    db.record_llm_call("sess-b", now, "m2", "anthropic", 150, 35, 0.03, 333)
    db.record_tool_call("sess-b", now, "terminal", False, 950)
    db.record_tool_call("sess-b", now, "terminal", False, 870)
    db.end_run("sess-b", "interrupted")

    analytics = serve_module.api_tool_analytics(window_hours=24, include_deleted=True)
    by_tool = {row["tool_name"]: row for row in analytics["by_tool"]}
    assert analytics["overall"]["failed_calls"] == 2
    assert by_tool["terminal"]["failed_calls"] == 2
    assert by_tool["terminal"]["failure_pct"] == 100.0

    errors = serve_module.api_error_center(window_hours=24, include_deleted=True)
    assert errors["summary"]["runs"]["interrupted_runs"] == 1
    assert errors["summary"]["tools"]["failed_tool_calls"] == 2
    assert errors["failed_tools"][0]["tool_name"] == "terminal"
    assert any(row["kind"] == "tool_failure" for row in errors["incidents"])


def test_api_provider_health_flags_estimated_and_failures(serve_module):
    now = db._utcnow()
    db.start_run("sess-health-ok", model="m1", platform="cli")
    db.record_llm_call(
        "sess-health-ok", now, "m1", "openrouter", 100, 20, 0.01, 100, estimated=False
    )
    db.end_run("sess-health-ok", "ok")

    db.start_run("sess-health-warn", model="m2", platform="discord")
    db.record_llm_call("sess-health-warn", now, "m2", "nous", 120, 40, 0.02, 250, estimated=True)
    db.record_llm_call("sess-health-warn", now, "m2", "nous", 100, 30, 0.02, 300, estimated=True)
    db.end_run("sess-health-warn", "error")

    health = serve_module.api_provider_health(window_hours=24)
    by_provider = {row["provider"]: row for row in health["rows"]}
    assert by_provider["nous"]["estimated_pct"] == 100.0
    assert by_provider["nous"]["failed_runs_current"] == 1
    assert by_provider["nous"]["health"] in {"warn", "error"}
    assert by_provider["openrouter"]["calls_current"] == 1


def test_operator_followup_api_surfaces(serve_module):
    now = db._utcnow()
    db.start_run("cron_job-a_20260613_120000", model="m1", platform="cron", cron_job_id="job-a")
    db.record_llm_call(
        "cron_job-a_20260613_120000",
        now,
        "m1",
        "openrouter",
        1000,
        100,
        0.05,
        800,
        cache_read_tokens=300,
    )
    db.record_tool_call("cron_job-a_20260613_120000", now, "terminal", False, 1200)
    db.end_run("cron_job-a_20260613_120000", "error")

    db.start_run("sess-model-ok", model="m2", platform="cli")
    db.record_llm_call(
        "sess-model-ok", now, "m2", "nous", 500, 250, 0.01, 400, cache_read_tokens=500
    )
    db.record_tool_call("sess-model-ok", now, "read_file", True, 20)
    db.end_run("sess-model-ok", "ok")

    efficiency = serve_module.api_model_efficiency(window_hours=24, include_deleted=True)
    by_model = {row["model"]: row for row in efficiency}
    assert by_model["m2"]["output_input_ratio"] == 0.5
    assert by_model["m2"]["cache_hit_share_pct"] == 50.0
    assert "efficiency_score" in by_model["m2"]

    # Second call must read from the SQLite cache (rows_count > 0 in status).
    status = serve_module.api_model_efficiency_cache_status()
    assert any(e["window_hours"] == 24 and e["include_deleted"] for e in status["entries"]), status
    cached = serve_module.api_model_efficiency(window_hours=24, include_deleted=True)
    assert cached == efficiency

    heatmap = serve_module.api_tool_failure_heatmap(window_hours=24, include_deleted=True)
    terminal_rows = [row for row in heatmap if row["tool_name"] == "terminal"]
    assert terminal_rows
    assert terminal_rows[0]["failed_calls"] == 1
    assert terminal_rows[0]["failure_pct"] == 100.0

    cron_waste = serve_module.api_cron_failure_waste(window_hours=24, include_deleted=True)
    by_cron = {row["cron_job_id"]: row for row in cron_waste}
    assert by_cron["job-a"]["failed_runs"] == 1
    assert by_cron["job-a"]["wasted_tokens"] == 1400
    assert "failure-rate" in by_cron["job-a"]["risks"]


def test_model_period_trends_and_share_comparison(serve_module):
    db.start_run("sess-may-m1", model="gpt-5.4", platform="cli")
    db.record_llm_call(
        "sess-may-m1", "2026-05-15T10:00:00+00:00", "gpt-5.4", "openai-codex", 100, 50, 0.01, 120
    )
    db.end_run("sess-may-m1", "ok")

    db.start_run("sess-may-m2", model="claude", platform="discord")
    db.record_llm_call(
        "sess-may-m2", "2026-05-16T10:00:00+00:00", "claude", "anthropic", 50, 50, 0.02, 140
    )
    db.end_run("sess-may-m2", "ok")

    db.start_run("sess-june-m1", model="gpt-5.4", platform="cli")
    db.record_llm_call(
        "sess-june-m1", "2026-06-10T10:00:00+00:00", "gpt-5.4", "openai-codex", 300, 100, 0.03, 220
    )
    db.end_run("sess-june-m1", "ok")

    db.start_run("sess-june-m2", model="claude", platform="discord")
    db.record_llm_call(
        "sess-june-m2", "2026-06-11T10:00:00+00:00", "claude", "anthropic", 100, 100, 0.06, 180
    )
    db.end_run("sess-june-m2", "ok")

    trends = serve_module.api_model_period_trends(
        window_hours=0, granularity="month", metric="tokens", top_n=2, limit_periods=12
    )
    assert trends["granularity"] == "month"
    assert trends["models"] == ["gpt-5.4", "claude"]
    assert [row["period"] for row in trends["rows"]] == ["2026-05", "2026-06"]
    june = trends["rows"][-1]
    assert june["models"]["gpt-5.4"]["total_tokens"] == 400
    assert june["models"]["claude"]["total_tokens"] == 200
    assert june["totals"]["total_tokens"] == 600

    comparison = serve_module.api_model_share_comparison(
        window_hours=0, granularity="month", limit=10
    )
    assert comparison["current_period"] == "2026-06"
    assert comparison["previous_period"] == "2026-05"
    by_model = {row["model"]: row for row in comparison["rows"]}
    assert by_model["gpt-5.4"]["current_token_share_pct"] == pytest.approx(66.67, abs=0.01)
    assert by_model["gpt-5.4"]["previous_token_share_pct"] == pytest.approx(60.0, abs=0.01)
    assert by_model["gpt-5.4"]["token_share_delta_pct"] == pytest.approx(6.67, abs=0.01)
    assert by_model["claude"]["current_cost_share_pct"] == pytest.approx(66.67, abs=0.01)


def test_model_share_comparison_requires_two_periods(serve_module):
    db.start_run("sess-only", model="gpt-5.4", platform="cli")
    db.record_llm_call(
        "sess-only", "2026-06-10T10:00:00+00:00", "gpt-5.4", "openai-codex", 300, 100, 0.03, 220
    )
    db.end_run("sess-only", "ok")

    comparison = serve_module.api_model_share_comparison(
        window_hours=0, granularity="month", limit=10
    )
    assert comparison["current_period"] == "2026-06"
    assert comparison["previous_period"] is None
    assert comparison["rows"] == []


def test_model_period_trends_week_groups_by_monday_start(serve_module):
    db.start_run("sess-week-a", model="gpt-5.4", platform="cli")
    db.record_llm_call(
        "sess-week-a", "2025-12-29T10:00:00+00:00", "gpt-5.4", "openai-codex", 100, 0, 0.01, 100
    )
    db.end_run("sess-week-a", "ok")

    db.start_run("sess-week-b", model="gpt-5.4", platform="cli")
    db.record_llm_call(
        "sess-week-b", "2026-01-02T10:00:00+00:00", "gpt-5.4", "openai-codex", 200, 0, 0.02, 100
    )
    db.end_run("sess-week-b", "ok")

    trends = serve_module.api_model_period_trends(
        window_hours=0, granularity="week", metric="tokens", top_n=2, limit_periods=12
    )
    assert [row["period"] for row in trends["rows"]] == ["2025-12-29"]
    assert trends["rows"][0]["models"]["gpt-5.4"]["total_tokens"] == 300


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_budget_window_bounds_follow_viewer_timezone_daily(serve_module):
    bounds = serve_module._budget_window_bounds_utc(
        "daily",
        "Asia/Dhaka",
        now_utc=datetime(2026, 6, 13, 18, 30, tzinfo=timezone.utc),
    )
    assert bounds["viewer_timezone"] == "Asia/Dhaka"
    assert bounds["window_start_utc"] == "2026-06-13T18:00:00+00:00"
    assert bounds["window_end_utc"] == "2026-06-14T18:00:00+00:00"


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_budget_window_bounds_follow_viewer_timezone_monthly(serve_module):
    bounds = serve_module._budget_window_bounds_utc(
        "monthly",
        "Asia/Dhaka",
        now_utc=datetime(2026, 12, 31, 20, 30, tzinfo=timezone.utc),
    )
    assert bounds["viewer_timezone"] == "Asia/Dhaka"
    assert bounds["window_start_utc"] == "2026-12-31T18:00:00+00:00"
    assert bounds["window_end_utc"] == "2027-01-31T18:00:00+00:00"


def test_dashboard_viewer_tz_honors_utc_without_zoneinfo(serve_module, monkeypatch):
    # UTC needs no timezone database, so an explicit "UTC" request must be honored
    # even when zoneinfo is unavailable (e.g. Python 3.8, where ZoneInfo is None) —
    # not silently replaced by the server's local timezone.
    monkeypatch.setattr(serve_module, "ZoneInfo", None)
    tzinfo, label = serve_module._dashboard_viewer_tz("UTC")
    assert label == "UTC"
    assert tzinfo == timezone.utc


def test_budget_update_returns_viewer_timezone_metadata(serve_module, tmp_path):
    import sqlite3

    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE runs (started_at TEXT, cost_usd REAL, estimated_llm_calls INTEGER, api_calls INTEGER)"
    )
    conn.execute(
        "INSERT INTO runs (started_at, cost_usd, estimated_llm_calls, api_calls) VALUES (?, ?, ?, ?)",
        ("2026-06-13T01:00:00+00:00", 0.5, 0, 1),
    )
    conn.commit()
    conn.close()

    budget_path = tmp_path / "budget.yaml"
    budget_path.write_text(
        "budgets:\n  global:\n    daily_usd: 5.0\n    monthly_usd: 100.0\nthresholds:\n  soft_pct: 0.8\n  hard_pct: 1.0\non_estimated:\n  mode: warn_only\n"
    )

    serve_module.DB_PATH = db_path
    serve_module._local.c = None

    updated = serve_module.api_budget_update(
        {"scope": "global", "window": "daily", "limit_usd": 5.0}, "UTC"
    )
    expected = serve_module.api_budget("UTC")

    updated_daily = next(x for x in updated["budgets"] if x["scope"] == "global/daily")
    expected_daily = next(x for x in expected["budgets"] if x["scope"] == "global/daily")
    assert updated_daily["viewer_timezone"] == expected_daily["viewer_timezone"] == "UTC"
    assert updated_daily["window_start_utc"] == expected_daily["window_start_utc"]
    assert updated_daily["window_end_utc"] == expected_daily["window_end_utc"]


def test_budget_update_concurrent_no_lost_updates(serve_module, tmp_path):
    """Issue #147 (second surface): concurrent dashboard budget writes must not lose updates.

    Mirrors the budget.py concurrency test for the standalone dashboard writer,
    which shares NO code with the plugin (test_dashboard_plugin_isolation.py)
    and therefore carries its own copy of the ``_budget_lock`` primitive. Six
    threads — one per distinct (scope, window) combo — are Barrier-synchronized
    so all read-modify-write cycles begin together. Without the shared
    ``budget.yaml.lock`` flock, later writers' ``os.replace`` would clobber
    earlier keys; with the lock all six survive.
    """
    import sqlite3
    import threading

    import yaml

    now_iso = "2026-06-13T01:00:00+00:00"
    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE runs (started_at TEXT, cost_usd REAL, "
        "estimated_llm_calls INTEGER, api_calls INTEGER)"
    )
    conn.execute(
        "INSERT INTO runs (started_at, cost_usd, estimated_llm_calls, api_calls) "
        "VALUES (?, ?, ?, ?)",
        (now_iso, 0.5, 0, 1),
    )
    conn.commit()
    conn.close()

    budget_path = tmp_path / "budget.yaml"
    budget_path.write_text("budgets: {}\n")

    serve_module.DB_PATH = db_path
    serve_module._local.c = None

    combos = [
        ("global", "daily"),
        ("global", "monthly"),
        ("per_cron_job", "daily"),
        ("per_cron_job", "monthly"),
        ("per_sender", "daily"),
        ("per_sender", "monthly"),
    ]
    n = len(combos)
    barrier = threading.Barrier(n)
    errors = []

    def writer(i):
        scope, window = combos[i]
        try:
            barrier.wait()
            serve_module.api_budget_update(
                {"scope": scope, "window": window, "limit_usd": float(i)}, "UTC"
            )
        except Exception as e:  # noqa: BLE001
            errors.append(e)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == [], f"concurrent dashboard writers errored: {errors}"

    # All six distinct scope/window keys must survive the concurrent writes.
    raw = yaml.safe_load(budget_path.read_text()) or {}
    budgets = raw.get("budgets", {})
    for i, (scope, window) in enumerate(combos):
        node = budgets.get(scope, {})
        if scope != "global":
            node = node.get("default", {})
        assert node.get(f"{window}_usd") == float(i), (
            f"{scope}/{window} lost update under concurrency"
        )


def test_api_budget_surfaces_per_profile_budgets(serve_module, tmp_path):
    import sqlite3

    now_iso = datetime.now(timezone.utc).isoformat()

    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE runs (started_at TEXT, cost_usd REAL, estimated_llm_calls INTEGER, "
        "api_calls INTEGER, profile TEXT)"
    )
    conn.execute(
        "INSERT INTO runs (started_at, cost_usd, estimated_llm_calls, api_calls, profile) "
        "VALUES (?, ?, ?, ?, ?)",
        (now_iso, 2.0, 0, 1, "faro"),
    )
    conn.execute(
        "INSERT INTO runs (started_at, cost_usd, estimated_llm_calls, api_calls, profile) "
        "VALUES (?, ?, ?, ?, ?)",
        (now_iso, 1.0, 0, 1, "nadia"),
    )
    conn.commit()
    conn.close()

    budget_path = tmp_path / "budget.yaml"
    budget_path.write_text(
        "budgets:\n"
        "  global:\n"
        "    daily_usd: 5.0\n"
        "  per_profile:\n"
        "    default:\n"
        "      daily_usd: 10.0\n"
        "    overrides:\n"
        "      faro:\n"
        "        daily_usd: 20.0\n"
        "thresholds:\n"
        "  soft_pct: 0.8\n"
        "  hard_pct: 1.0\n"
    )

    serve_module.DB_PATH = db_path
    serve_module._local.c = None

    out = serve_module.api_budget("UTC")
    by_scope = {x["scope"]: x for x in out["budgets"]}

    faro = by_scope["profile:faro/daily"]
    assert faro["scope_id"] == "faro"
    assert faro["limit"] == 20.0  # override beats default
    assert faro["spent"] == 2.0
    assert faro["pct"] == 10.0
    assert faro["level"] == "ok"

    nadia = by_scope["profile:nadia/daily"]
    assert nadia["scope_id"] == "nadia"
    assert nadia["limit"] == 10.0  # default applies when no override
    assert nadia["spent"] == 1.0

    # Global scope still present alongside the per-profile scopes.
    assert "global/daily" in by_scope


def test_budget_update_per_profile_round_trip(serve_module, tmp_path):
    """per_profile must be writable via POST /api/budget and surface in the panel.

    Regression for #161: ALLOWED_SCOPES rejected per_profile, so the standalone
    dashboard could not create or edit a profile-scoped budget even though chat
    (/budget) and the CLI accept it. The form has no scope_id field, so the edit
    lands in the shared default bucket, mirroring budget._resolve_limits.
    """
    import sqlite3

    import yaml

    now_iso = datetime.now(timezone.utc).isoformat()

    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE runs (started_at TEXT, cost_usd REAL, estimated_llm_calls INTEGER, "
        "api_calls INTEGER, profile TEXT)"
    )
    conn.execute(
        "INSERT INTO runs (started_at, cost_usd, estimated_llm_calls, api_calls, profile) "
        "VALUES (?, ?, ?, ?, ?)",
        (now_iso, 1.5, 0, 1, "faro"),
    )
    conn.commit()
    conn.close()

    budget_path = tmp_path / "budget.yaml"
    budget_path.write_text("budgets: {}\n")

    serve_module.DB_PATH = db_path
    serve_module._local.c = None

    # Create: per_profile daily limit via the same path the form uses.
    updated = serve_module.api_budget_update(
        {"scope": "per_profile", "window": "daily", "limit_usd": 20.0}, "UTC"
    )
    assert "error" not in updated, updated

    # The write lands in the nested default bucket the engine reads from.
    raw = yaml.safe_load(budget_path.read_text()) or {}
    assert raw["budgets"]["per_profile"]["default"]["daily_usd"] == 20.0

    # List: the panel now surfaces the profile-scoped budget.
    out = serve_module.api_budget("UTC")
    by_scope = {x["scope"]: x for x in out["budgets"]}
    faro = by_scope["profile:faro/daily"]
    assert faro["scope_id"] == "faro"
    assert faro["limit"] == 20.0
    assert faro["spent"] == 1.5

    # Detail pre-fill resolves the default bucket, not a flat key.
    detail = serve_module.api_budget_detail("per_profile", "daily", "UTC")
    assert detail["limit_usd"] == 20.0


@pytest.mark.parametrize(
    ("scope", "engine_scope"),
    [
        ("global", "global"),
        ("per_cron_job", "cron_job"),
        ("per_sender", "sender"),
        ("per_profile", "profile"),
    ],
)
def test_budget_update_reaches_the_budget_engine(serve_module, scope, engine_scope):
    """A limit saved from the form must be the limit the engine enforces.

    per_cron_job / per_sender were written flat (`per_sender.daily_usd`) while
    budget._resolve_limits reads `per_sender.default.daily_usd`: the dashboard
    reported success and nothing was ever enforced. The leftover flat key is
    dropped on the next save, and the detail endpoint must not present it as
    active before that.
    """
    import yaml
    from hermes_telemetry import budget, db

    db._get_conn()
    serve_module.DB_PATH = budget._budget_path().parent / "telemetry.db"
    serve_module._local.c = None
    nested = scope != "global"
    seed = {"budgets": {scope: {"daily_usd": 99.0, "overrides": {"vip": {"daily_usd": 50.0}}}}}
    budget._budget_path().write_text(yaml.safe_dump(seed if nested else {"budgets": None}))

    if nested:
        assert serve_module.api_budget_detail(scope, "daily", "UTC")["limit_usd"] is None

    out = serve_module.api_budget_update(
        {"scope": scope, "window": "daily", "limit_usd": 7.0}, "UTC"
    )
    assert "error" not in out, out

    budget.reload_config()
    assert budget._resolve_limits(engine_scope, "someone") == {"daily_usd": 7.0}
    assert serve_module.api_budget_detail(scope, "daily", "UTC")["limit_usd"] == 7.0
    if nested:
        assert budget._resolve_limits(engine_scope, "vip") == {"daily_usd": 50.0}
        raw = yaml.safe_load(budget._budget_path().read_text())
        assert "daily_usd" not in raw["budgets"][scope]


def test_budget_panel_edit_button_skips_per_profile_rows():
    """Per-profile rows are read-only in the standalone panel: the edit modal
    (api_budget_detail / api_budget_update) only accepts ALLOWED_SCOPES, so an
    Edit button on a "profile:<name>/<window>" row opens a modal that errors."""
    html = (Path(__file__).parent.parent / "dashboard" / "index.html").read_text(encoding="utf-8")
    start = html.index("function renderBudget(data)")
    body = html[start : html.index("\nfunction ", start + 1)]
    edit_btn = body.index("budget-edit-btn")
    gate = body.rfind("s.scope_id", 0, edit_btn)
    assert gate != -1, "renderBudget must gate the Edit button on s.scope_id"


def test_budget_detail_restores_default_thresholds(serve_module, tmp_path):
    import sqlite3

    db_path = tmp_path / "telemetry.db"
    conn = sqlite3.connect(db_path)
    conn.execute(
        "CREATE TABLE runs (started_at TEXT, cost_usd REAL, estimated_llm_calls INTEGER, api_calls INTEGER)"
    )
    conn.commit()
    conn.close()

    budget_path = tmp_path / "budget.yaml"
    budget_path.write_text("budgets:\n  global:\n    daily_usd: 5.0\n")

    serve_module.DB_PATH = db_path
    serve_module._local.c = None

    detail = serve_module.api_budget_detail("global", "daily", "UTC")
    assert detail["soft_pct"] == 0.8
    assert detail["hard_pct"] == 1.0
    assert detail["on_estimated_mode"] == "warn_only"


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_dashboard_period_helper_respects_viewer_timezone(serve_module):
    assert (
        serve_module._sqlite_dashboard_period("2026-06-13T18:30:00+00:00", "day", "Asia/Dhaka")
        == "2026-06-14"
    )
    assert (
        serve_module._sqlite_dashboard_period("2026-06-13T18:30:00+00:00", "day", "UTC")
        == "2026-06-13"
    )


def test_parse_window_hours_supports_subhour_ranges(serve_module):
    assert serve_module._parse_window_hours("0.25") == 0.25
    assert serve_module._parse_window_hours("0") == 0.0


def test_state_rows_cannot_write_to_hermes_state_db(serve_module, monkeypatch, tmp_path):
    """state.db belongs to Hermes: the connection itself must refuse writes."""
    state_db = tmp_path / "state.db"
    _seed_state_db(state_db, [(1.0, "user", "u1")])
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)

    with pytest.raises(sqlite3.OperationalError, match="readonly"):
        serve_module._state_rows("DELETE FROM messages")

    assert serve_module._state_rows("SELECT COUNT(*) AS n FROM messages") == [{"n": 1}]


def test_state_rows_opens_home_with_uri_special_characters(serve_module, monkeypatch, tmp_path):
    """A read-only open goes through a file: URI, so '?', '#' and '%' need escaping."""
    home = tmp_path / "we?ird#100%"
    home.mkdir()
    _seed_state_db(home / "state.db", [(1.0, "user", "u1")])
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", home / "state.db")

    assert serve_module._state_rows("SELECT COUNT(*) AS n FROM messages") == [{"n": 1}]


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_daily_token_chart_groups_by_viewer_timezone_day(serve_module, monkeypatch, tmp_path):
    state_db = tmp_path / "state.db"
    _seed_state_db(state_db, [])
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T17:00:00+00:00")
    db.start_run("tz-a", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "tz-a", "2026-06-13T17:30:00+00:00", "gpt-5.4", "openai-codex", 100, 10, 0.01, 50
    )
    db.end_run("tz-a", "ok", ended_at="2026-06-13T17:35:00+00:00")

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T18:00:00+00:00")
    db.start_run("tz-b", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "tz-b", "2026-06-13T18:30:00+00:00", "gpt-5.4", "openai-codex", 200, 20, 0.02, 50
    )
    db.end_run("tz-b", "ok", ended_at="2026-06-13T18:35:00+00:00")

    utc_rows = serve_module.api_daily_token_chart(window_hours=0, limit_days=10, tz_name="UTC")
    dhaka_rows = serve_module.api_daily_token_chart(
        window_hours=0, limit_days=10, tz_name="Asia/Dhaka"
    )

    assert [row["day"] for row in utc_rows] == ["2026-06-13"]
    assert utc_rows[0]["api_calls"] == 2
    assert [row["day"] for row in dhaka_rows] == ["2026-06-13", "2026-06-14"]
    assert dhaka_rows[0]["api_calls"] == 1
    assert dhaka_rows[1]["api_calls"] == 1


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_daily_token_chart_supports_hourly_granularity(serve_module, monkeypatch, tmp_path):
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 13, 10, 5, tzinfo=timezone.utc).timestamp(), "user", "u1"),
            (datetime(2026, 6, 13, 10, 6, tzinfo=timezone.utc).timestamp(), "assistant", "a1"),
            (datetime(2026, 6, 13, 11, 5, tzinfo=timezone.utc).timestamp(), "user", "u2"),
            (datetime(2026, 6, 13, 11, 6, tzinfo=timezone.utc).timestamp(), "assistant", "a2"),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T09:55:00+00:00")
    db.start_run("hour-a", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "hour-a", "2026-06-13T10:15:00+00:00", "gpt-5.4", "openai-codex", 100, 20, 0.01, 50
    )
    db.end_run("hour-a", "ok", ended_at="2026-06-13T10:20:00+00:00")

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T10:55:00+00:00")
    db.start_run("hour-b", model="gpt-5.4", platform="cron")
    db.record_llm_call(
        "hour-b", "2026-06-13T11:25:00+00:00", "gpt-5.4", "openai-codex", 200, 30, 0.02, 50
    )
    db.end_run("hour-b", "ok", ended_at="2026-06-13T11:30:00+00:00")

    rows = serve_module.api_daily_token_chart(
        window_hours=0, limit_days=48, granularity="hour", tz_name="UTC"
    )

    assert [row["day"] for row in rows] == [
        "2026-06-13T09:00",
        "2026-06-13T10:00",
        "2026-06-13T11:00",
    ]
    assert rows[0]["request_runs"] == 1
    assert rows[1]["api_calls"] == 1
    assert rows[1]["message_runs"] == 2
    assert rows[2]["api_calls"] == 1


@pytest.mark.skipif(sys.version_info < (3, 9), reason="zoneinfo requires Python 3.9+")
def test_daily_token_chart_supports_minute_granularity(serve_module, monkeypatch, tmp_path):
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 13, 10, 15, tzinfo=timezone.utc).timestamp(), "user", "u1"),
            (datetime(2026, 6, 13, 10, 15, tzinfo=timezone.utc).timestamp(), "assistant", "a1"),
            (datetime(2026, 6, 13, 10, 17, tzinfo=timezone.utc).timestamp(), "user", "u2"),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T10:10:00+00:00")
    db.start_run("minute-a", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "minute-a", "2026-06-13T10:15:20+00:00", "gpt-5.4", "openai-codex", 100, 20, 0.01, 50
    )
    db.record_tool_call("minute-a", "2026-06-13T10:15:30+00:00", "read_file", True, 10)
    db.end_run("minute-a", "ok", ended_at="2026-06-13T10:15:40+00:00")

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-13T10:16:00+00:00")
    db.start_run("minute-b", model="gpt-5.4", platform="cron")
    db.record_llm_call(
        "minute-b", "2026-06-13T10:17:10+00:00", "gpt-5.4", "openai-codex", 200, 30, 0.02, 50
    )
    db.end_run("minute-b", "ok", ended_at="2026-06-13T10:17:20+00:00")

    rows = serve_module.api_daily_token_chart(
        window_hours=0, limit_days=20, granularity="minute", tz_name="UTC"
    )

    by_day = {row["day"]: row for row in rows}
    assert set(by_day) == {
        "2026-06-13T10:10",
        "2026-06-13T10:15",
        "2026-06-13T10:16",
        "2026-06-13T10:17",
    }
    assert by_day["2026-06-13T10:10"]["request_runs"] == 1
    assert by_day["2026-06-13T10:15"]["api_calls"] == 1
    assert by_day["2026-06-13T10:15"]["tool_calls"] == 1
    assert by_day["2026-06-13T10:15"]["message_runs"] == 2
    assert by_day["2026-06-13T10:16"]["request_runs"] == 1
    assert by_day["2026-06-13T10:17"]["api_calls"] == 1


def test_daily_token_chart_includes_requests_cost_savings_and_messages(
    serve_module, monkeypatch, tmp_path
):
    _seed_cron_history(
        serve_module,
        [
            {
                "id": "trend-cron",
                "name": "Trend Cron",
                "schedule_display": "0 * * * *",
                "repeat": {"completed": 1},
                "last_run_at": "2026-06-10T11:10:00+00:00",
                "last_status": "ok",
                "enabled": True,
            }
        ],
        [("trend-cron", "2026-06-10_11-10-00")],
    )
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 10, 10, 1, tzinfo=timezone.utc).timestamp(), "user", "hello"),
            (datetime(2026, 6, 10, 10, 2, tzinfo=timezone.utc).timestamp(), "assistant", "hi"),
            (datetime(2026, 6, 10, 10, 3, tzinfo=timezone.utc).timestamp(), "assistant", ""),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T09:50:00+00:00")

    db.start_run("trend-a", model="gpt-5.4", platform="discord")
    db.record_tool_call("trend-a", "2026-06-10T10:05:00+00:00", "search_files", True, 15)
    db.record_tool_call("trend-a", "2026-06-10T10:06:00+00:00", "read_file", True, 20)
    db.record_llm_call(
        "trend-a",
        "2026-06-10T10:00:00+00:00",
        "gpt-5.4",
        "openai-codex",
        100,
        50,
        0.03,
        120,
        cache_read_tokens=150,
        cache_write_tokens=20,
        reasoning_tokens=10,
    )
    db.end_run("trend-a", "ok", ended_at="2026-06-10T10:10:00+00:00")

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T11:00:00+00:00")
    db.start_run("trend-cron", model="gpt-5.4", platform="cron")
    db.record_tool_call("trend-cron", "2026-06-10T11:05:00+00:00", "browser_navigate", True, 25)
    db.end_run("trend-cron", "ok", ended_at="2026-06-10T11:10:00+00:00")

    rows = serve_module.api_daily_token_chart(window_hours=0, limit_days=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["day"] == "2026-06-10"
    assert row["api_calls"] == 1
    assert row["request_runs"] == 2
    assert row["tool_calls"] == 3
    assert row["cron_job_runs"] == 1
    assert row["message_runs"] == 2
    assert row["user_messages"] == 1
    assert row["assistant_messages"] == 1
    assert row["cost_usd"] == pytest.approx(0.03, abs=1e-6)
    assert row["total_tokens"] == 330
    assert row["estimated_savings_usd"] == pytest.approx(0.025, abs=1e-6)
    assert row["savings_pct"] == pytest.approx(45.45, abs=0.01)


def test_daily_token_chart_hides_deleted_sessions_like_dashboard_tables(
    serve_module, monkeypatch, tmp_path
):
    _seed_cron_history(
        serve_module,
        [
            {
                "id": "alpha",
                "name": "Cron Alpha",
                "schedule_display": "0 * * * *",
                "repeat": {"completed": 1},
                "last_run_at": "2026-06-10T12:10:00+00:00",
                "last_status": "ok",
                "enabled": True,
            }
        ],
        [("alpha", "2026-06-10_12-10-00")],
    )
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 10, 10, 1, tzinfo=timezone.utc).timestamp(), "user", "visible user"),
            (
                datetime(2026, 6, 10, 10, 2, tzinfo=timezone.utc).timestamp(),
                "assistant",
                "visible assistant",
            ),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)
    monkeypatch.setattr(
        serve_module, "_active_hermes_session_ids", lambda: ({"sess-visible"}, True)
    )
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T09:55:00+00:00")

    db.start_run("sess-visible", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "sess-visible", "2026-06-10T10:00:00+00:00", "gpt-5.4", "openai-codex", 100, 50, 0.03, 120
    )
    db.end_run("sess-visible", "ok", ended_at="2026-06-10T10:10:00+00:00")

    db.start_run("sess-hidden", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "sess-hidden", "2026-06-10T11:00:00+00:00", "gpt-5.4", "openai-codex", 200, 75, 0.05, 100
    )
    db.end_run("sess-hidden", "ok", ended_at="2026-06-10T11:10:00+00:00")

    db.start_run("cron_alpha", model="gpt-5.4", platform="cron")
    db.record_llm_call(
        "cron_alpha", "2026-06-10T12:00:00+00:00", "gpt-5.4", "openai-codex", 80, 20, 0.01, 90
    )
    db.end_run("cron_alpha", "ok", ended_at="2026-06-10T12:10:00+00:00")

    rows = serve_module.api_daily_token_chart(window_hours=0, limit_days=10)
    assert len(rows) == 1
    row = rows[0]
    assert row["api_calls"] == 2
    assert row["request_runs"] == 2
    assert row["cron_job_runs"] == 1
    assert row["message_runs"] == 2
    assert row["user_messages"] == 1
    assert row["assistant_messages"] == 1
    assert row["tokens_in"] == 180
    assert row["tokens_out"] == 70


def test_daily_token_chart_include_deleted_restores_archived_sessions(
    serve_module, monkeypatch, tmp_path
):
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 10, 10, 1, tzinfo=timezone.utc).timestamp(), "user", "first user"),
            (
                datetime(2026, 6, 10, 10, 2, tzinfo=timezone.utc).timestamp(),
                "assistant",
                "first assistant",
            ),
            (datetime(2026, 6, 10, 11, 1, tzinfo=timezone.utc).timestamp(), "user", "second user"),
            (
                datetime(2026, 6, 10, 11, 2, tzinfo=timezone.utc).timestamp(),
                "assistant",
                "second assistant",
            ),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)
    monkeypatch.setattr(
        serve_module, "_active_hermes_session_ids", lambda: ({"sess-visible"}, True)
    )
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T09:55:00+00:00")

    db.start_run("sess-visible", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "sess-visible", "2026-06-10T10:00:00+00:00", "gpt-5.4", "openai-codex", 100, 50, 0.03, 120
    )
    db.end_run("sess-visible", "ok", ended_at="2026-06-10T10:10:00+00:00")

    db.start_run("sess-hidden", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "sess-hidden", "2026-06-10T11:00:00+00:00", "gpt-5.4", "openai-codex", 200, 75, 0.05, 100
    )
    db.end_run("sess-hidden", "ok", ended_at="2026-06-10T11:10:00+00:00")

    rows = serve_module.api_daily_token_chart(window_hours=0, limit_days=10, include_deleted=True)
    assert len(rows) == 1
    row = rows[0]
    assert row["api_calls"] == 2
    assert row["request_runs"] == 2
    assert row["message_runs"] == 4
    assert row["user_messages"] == 2
    assert row["assistant_messages"] == 2
    assert row["tokens_in"] == 300
    assert row["tokens_out"] == 125


def test_daily_token_chart_supports_weekly_granularity(serve_module, monkeypatch, tmp_path):
    _seed_cron_history(
        serve_module,
        [
            {
                "id": "week-b",
                "name": "Week B",
                "schedule_display": "0 * * * *",
                "repeat": {"completed": 1},
                "last_run_at": "2026-06-12T09:10:00+00:00",
                "last_status": "ok",
                "enabled": True,
            }
        ],
        [("week-b", "2026-06-12_09-10-00")],
    )
    state_db = tmp_path / "state.db"
    _seed_state_db(
        state_db,
        [
            (datetime(2026, 6, 10, 10, 1, tzinfo=timezone.utc).timestamp(), "user", "u1"),
            (datetime(2026, 6, 10, 10, 2, tzinfo=timezone.utc).timestamp(), "assistant", "a1"),
            (datetime(2026, 6, 12, 9, 0, tzinfo=timezone.utc).timestamp(), "user", "u2"),
            (datetime(2026, 6, 12, 9, 1, tzinfo=timezone.utc).timestamp(), "assistant", "a2"),
        ],
    )
    monkeypatch.setattr(serve_module, "STATE_DB_PATH", state_db)
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T08:00:00+00:00")

    db.start_run("week-a", model="gpt-5.4", platform="discord")
    db.record_llm_call(
        "week-a", "2026-06-10T10:00:00+00:00", "gpt-5.4", "openai-codex", 100, 50, 0.03, 100
    )
    db.end_run("week-a", "ok", ended_at="2026-06-10T10:10:00+00:00")

    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-12T08:00:00+00:00")
    db.start_run("week-b", model="gpt-5.4", platform="cron")
    db.record_llm_call(
        "week-b", "2026-06-12T09:00:00+00:00", "gpt-5.4", "openai-codex", 200, 75, 0.05, 100
    )
    db.end_run("week-b", "ok", ended_at="2026-06-12T09:10:00+00:00")

    rows = serve_module.api_daily_token_chart(window_hours=0, limit_days=10, granularity="week")
    assert len(rows) == 1
    row = rows[0]
    assert row["day"] == "2026-06-08"
    assert row["api_calls"] == 2
    assert row["request_runs"] == 2
    assert row["cron_job_runs"] == 1
    assert row["message_runs"] == 4
    assert row["tokens_in"] == 300
    assert row["tokens_out"] == 125


def test_api_summary_uses_tool_call_events_not_run_aggregate(serve_module, monkeypatch):
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T09:55:00+00:00")
    db.start_run("summary-tools", model="gpt-5.4", platform="discord")
    db.record_tool_call("summary-tools", "2026-06-10T10:00:00+00:00", "read_file", True, 10)
    db.record_tool_call("summary-tools", "2026-06-10T10:00:01+00:00", "search_files", True, 12)
    db.end_run("summary-tools", "ok", ended_at="2026-06-10T10:01:00+00:00")

    conn = sqlite3.connect(serve_module.DB_PATH)
    conn.execute("UPDATE runs SET tool_calls = 1 WHERE session_id = 'summary-tools'")
    conn.commit()
    conn.close()

    summary = serve_module.api_summary(window_hours=0)
    assert summary["runs"]["tool_calls"] == 2


def test_api_cron_includes_scheduler_runs_without_telemetry(serve_module, monkeypatch):
    _seed_cron_history(
        serve_module,
        [
            {
                "id": "script-only",
                "name": "Script Only",
                "schedule_display": "every 15m",
                "repeat": {"completed": 3},
                "last_run_at": "2026-06-10T12:30:00+00:00",
                "last_status": "ok",
                "enabled": True,
            },
            {
                "id": "telemetry-job",
                "name": "Telemetry Job",
                "schedule_display": "0 * * * *",
                "repeat": {"completed": 2},
                "last_run_at": "2026-06-10T11:00:00+00:00",
                "last_status": "ok",
                "enabled": True,
            },
        ],
        [
            ("script-only", "2026-06-10_12-00-00"),
            ("script-only", "2026-06-10_12-15-00"),
            ("script-only", "2026-06-10_12-30-00"),
            ("telemetry-job", "2026-06-10_11-00-00"),
        ],
    )
    monkeypatch.setattr(db, "_utcnow", lambda: "2026-06-10T10:55:00+00:00")
    db.start_run(
        "cron_telemetry-job_20260610_110000",
        model="gpt-5.4",
        platform="cron",
        cron_job_id="telemetry-job",
    )
    db.record_llm_call(
        "cron_telemetry-job_20260610_110000",
        "2026-06-10T11:00:00+00:00",
        "gpt-5.4",
        "openai-codex",
        50,
        10,
        0.01,
        80,
    )
    db.end_run("cron_telemetry-job_20260610_110000", "ok", ended_at="2026-06-10T11:05:00+00:00")

    rows = serve_module.api_cron(window_hours=0)
    by_job = {row["cron_job_id"]: row for row in rows}
    assert by_job["script-only"]["runs"] == 3
    assert by_job["script-only"]["tokens_in"] == 0
    assert by_job["script-only"]["last_status"] == "ok"
    assert by_job["telemetry-job"]["runs"] == 2
    assert by_job["telemetry-job"]["tokens_in"] == 50


def test_serve_db_path_honors_telemetry_home(tmp_path, monkeypatch):
    """serve.py resolves its telemetry DB from HERMES_TELEMETRY_HOME when set,
    but keeps state.db / cron on HERMES_HOME."""
    import importlib.util

    monkeypatch.setenv("HERMES_TELEMETRY_HOME", str(tmp_path / "shared"))
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "profile"))

    spec = importlib.util.spec_from_file_location("dashboard_serve_th", _SERVE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)

    assert tmp_path / "shared" / "telemetry" / "telemetry.db" == module.DB_PATH
    assert tmp_path / "profile" / "state.db" == module.STATE_DB_PATH
    assert tmp_path / "profile" / "cron" / "jobs.json" == module.CRON_JOBS_PATH


# ---------------------------------------------------------------------------
# Agent intelligence surfaces (efficiency / smells / forecast)
# ---------------------------------------------------------------------------


def test_api_efficiency_surface(serve_module):
    """api_efficiency returns aggregate + per-session scores; 'error' is penalized."""
    now = db._utcnow()
    db.start_run("s_ok", model="m", platform="cli")
    db.record_llm_call("s_ok", now, "m", "openai", 100, 200, 0.001, 50)
    db.end_run("s_ok", "ok")
    db.start_run("s_err", model="m", platform="cli")
    db.record_llm_call("s_err", now, "m", "openai", 100, 100, 0.001, 50)
    db.end_run("s_err", "error")

    out = serve_module.api_efficiency(window_hours=24, include_deleted=True)
    assert out["sessions_scored"] == 2
    by_sid = {s["session_id"]: s for s in out["sessions"]}
    # ok:    40 + min(60, 2.0*40)=60 - 0  - (1 call * 1.5) = 98.5
    # error: 40 + min(60, 1.0*40)=40 - 30 - (1 call * 1.5) = 48.5
    assert by_sid["s_ok"]["efficiency_score"] == 98.5
    assert by_sid["s_err"]["efficiency_score"] == 48.5
    assert out["average_score"] == pytest.approx((98.5 + 48.5) / 2, abs=0.05)


def test_api_smells_surface(serve_module):
    """api_smells surfaces detected anti-patterns."""
    now = db._utcnow()
    db.start_run("s_rot", model="m", platform="cli")
    db.record_llm_call("s_rot", now, "m", "openai", 10000, 500, 0.05, 100)
    db.end_run("s_rot", "ok")

    out = serve_module.api_smells(window_hours=24, include_deleted=True)
    assert out["count"] >= 1
    assert any(s["smell"] == "context_rotation" for s in out["smells"])


def test_api_budget_forecast_rejects_unknown_scope(serve_module):
    assert "error" in serve_module.api_budget_forecast(scope="bogus", window="daily")


def test_api_budget_forecast_scoped_reads_per_cron_job_budget(serve_module):
    """Regression: the standalone forecast must actually resolve a per_cron_job
    limit and filter cron spend (the previous `from . import budget` version
    threw ImportError under standalone load, and never mapped the scope)."""
    import yaml

    budget_path = serve_module.DB_PATH.parent / "budget.yaml"
    budget_path.parent.mkdir(parents=True, exist_ok=True)
    budget_path.write_text(
        yaml.safe_dump({"budgets": {"per_cron_job": {"default": {"daily_usd": 10.0}}}})
    )
    now = db._utcnow()
    db.start_run("cron-x", model="m", platform="cron", cron_job_id="job-x")
    db.record_llm_call("cron-x", now, "m", "openai", 100, 100, 2.0, 50)
    db.end_run("cron-x", "ok")

    out = serve_module.api_budget_forecast(scope="per_cron_job", window="daily", scope_id="job-x")
    assert out["enabled"] is True
    assert out["limit_usd"] == 10.0
    assert out["spent_so_far_usd"] >= 2.0
    assert out["status"] in ("ok", "soft", "hard")


def test_daily_token_chart_cache_hits_on_repeat(serve_module, monkeypatch):
    serve_module.DailyTokenChartCache.reset_for_tests()
    calls = {"n": 0}
    payload = [{"day": "2026-06-10", "total_tokens": 123, "api_calls": 1}]

    def fake_compute(**kwargs):
        calls["n"] += 1
        return payload

    monkeypatch.setattr(serve_module.DailyTokenChartCache, "start", lambda self: None)
    monkeypatch.setattr(serve_module, "_compute_daily_token_chart_rows", fake_compute)
    first = serve_module.api_daily_token_chart(
        window_hours=24, limit_days=26, include_deleted=True, granularity="hour", tz_name=None
    )
    second = serve_module.api_daily_token_chart(
        window_hours=24, limit_days=26, include_deleted=True, granularity="hour", tz_name=None
    )
    assert first == payload
    assert second == payload
    assert calls["n"] == 1
    serve_module.DailyTokenChartCache.reset_for_tests()


def test_providers_cache_hits_on_repeat(serve_module, monkeypatch):
    serve_module.ProvidersCache.reset_for_tests()
    calls = {"n": 0}
    payload = [
        {"provider": "openai-codex", "total_calls": 7, "cost_usd": 0.01, "total_tokens": 1000}
    ]

    def fake_compute(window_hours=24):
        calls["n"] += 1
        return payload

    monkeypatch.setattr(serve_module.ProvidersCache, "start", lambda self: None)
    monkeypatch.setattr(serve_module, "_compute_providers_rows", fake_compute)
    first = serve_module.api_providers(window_hours=24)
    second = serve_module.api_providers(window_hours=24)
    assert first == payload
    assert second == payload
    assert calls["n"] == 1
    serve_module.ProvidersCache.reset_for_tests()


def test_provider_health_cache_hits_on_repeat(serve_module, monkeypatch):
    serve_module.ProviderHealthCache.reset_for_tests()
    calls = {"n": 0}
    payload = {"window_hours": 24, "rows": [{"provider": "openai-codex", "health": "ok"}]}

    def fake_compute(window_hours=24):
        calls["n"] += 1
        return payload

    monkeypatch.setattr(serve_module.ProviderHealthCache, "start", lambda self: None)
    monkeypatch.setattr(serve_module, "_compute_provider_health", fake_compute)
    first = serve_module.api_provider_health(window_hours=24)
    second = serve_module.api_provider_health(window_hours=24)
    assert first == payload
    assert second == payload
    assert calls["n"] == 1
    serve_module.ProviderHealthCache.reset_for_tests()


def test_daily_model_chart_cache_hits_on_repeat(serve_module, monkeypatch):
    serve_module.DailyModelChartCache.reset_for_tests()
    calls = {"n": 0}
    payload = {
        "models": ["gpt-5.4"],
        "rows": [{"day": "2026-06-10", "models": {"gpt-5.4": 123}, "other": 0}],
    }

    def fake_compute(**kwargs):
        calls["n"] += 1
        return payload

    monkeypatch.setattr(serve_module.DailyModelChartCache, "start", lambda self: None)
    monkeypatch.setattr(serve_module, "_compute_daily_model_chart", fake_compute)
    first = serve_module.api_daily_model_chart(
        window_hours=24, limit_days=26, top_n=5, include_deleted=True, tz_name=None
    )
    second = serve_module.api_daily_model_chart(
        window_hours=24, limit_days=26, top_n=5, include_deleted=True, tz_name=None
    )
    assert first == payload
    assert second == payload
    assert calls["n"] == 1
    serve_module.DailyModelChartCache.reset_for_tests()


def test_dashboard_cache_refresh_concurrent_with_plugin_writes(serve_module, monkeypatch):
    import datetime
    import threading
    import time

    import hermes_telemetry.db as db_mod

    for cls_name in (
        "ProvidersCache",
        "ProviderHealthCache",
        "DailyTokenChartCache",
        "DailyModelChartCache",
        "ModelEfficiencyCache",
    ):
        cls = getattr(serve_module, cls_name)
        cls.reset_for_tests()
        monkeypatch.setattr(cls, "start", lambda self: None)

    errors = []
    n_threads = 4
    writes_per_thread = 8
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()

    def writer(thread_idx: int):
        db_mod._local.conn = None
        try:
            for j in range(writes_per_thread):
                sid = f"cache-race-{thread_idx}-{j}"
                db_mod.start_run(
                    sid, model="gpt-5.4", platform="cron", cron_job_id=f"job-{thread_idx}"
                )
                db_mod.record_llm_call(sid, now, "gpt-5.4", "openai", 100, 25, 0.001, 120)
                db_mod.record_tool_call(sid, now, "read_file", True, 10)
                db_mod.end_run(sid, "ok")
        except Exception as exc:
            errors.append(exc)
        finally:
            db_mod.close_thread_conn()

    def refresher():
        try:
            for _ in range(8):
                serve_module.ProvidersCache.instance().refresh(window_hours=24)
                serve_module.ProviderHealthCache.instance().refresh(window_hours=24)
                serve_module.DailyTokenChartCache.instance().refresh(
                    window_hours=24,
                    limit_days=26,
                    include_deleted=True,
                    granularity="hour",
                    tz_name=None,
                )
                serve_module.DailyModelChartCache.instance().refresh(
                    window_hours=24,
                    limit_days=26,
                    top_n=5,
                    include_deleted=True,
                    tz_name=None,
                )
                serve_module.ModelEfficiencyCache.instance().refresh(
                    window_hours=24, include_deleted=True
                )
                time.sleep(0.01)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=writer, args=(i,)) for i in range(n_threads)]
    refresh_thread = threading.Thread(target=refresher)
    refresh_thread.start()
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    refresh_thread.join()

    assert errors == [], f"concurrent cache/plugin errors: {errors}"
    db_mod._local.conn = None
    conn = db_mod._get_conn()
    expected = n_threads * writes_per_thread
    assert (
        conn.execute("SELECT COUNT(*) FROM runs WHERE session_id LIKE 'cache-race-%'").fetchone()[0]
        == expected
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM llm_calls WHERE session_id LIKE 'cache-race-%'"
        ).fetchone()[0]
        == expected
    )
    assert (
        conn.execute(
            "SELECT COUNT(*) FROM tool_calls WHERE session_id LIKE 'cache-race-%'"
        ).fetchone()[0]
        == expected
    )
    db_mod.close_thread_conn()


def test_model_efficiency_cache_hits_and_refresh(tmp_path, serve_module, monkeypatch):
    """Cache-backed model efficiency: first call seeds cache, second hits cache,
    and POST /api/model-efficiency/refresh rebuilds the cache."""
    serve_module.ModelEfficiencyCache.reset_for_tests()
    # Keep the background primer quiet so compute-call assertions stay deterministic.
    monkeypatch.setattr(
        serve_module.ModelEfficiencyCache,
        "_refresh_all",
        lambda self: {"skipped": "test"},
    )

    now = db._utcnow()
    db.start_run("sess-cache-1", model="gpt-5.4", platform="cli")
    db.record_llm_call("sess-cache-1", now, "gpt-5.4", "openai-codex", 1000, 200, 0.01, 120)
    db.end_run("sess-cache-1", "ok")

    compute_calls = {"n": 0}
    original = serve_module._compute_model_efficiency_rows

    def counting_compute(*args, **kwargs):
        compute_calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(serve_module, "_compute_model_efficiency_rows", counting_compute)

    # First call: live compute + seed cache (include_deleted=True because
    # sess-cache-1 is not present in Hermes' sessions.json).
    first = serve_module.api_model_efficiency(window_hours=24, include_deleted=True)
    assert any(row["model"] == "gpt-5.4" for row in first), first
    assert compute_calls["n"] == 1

    # Second call: must hit fresh cache (no recompute).
    second = serve_module.api_model_efficiency(window_hours=24, include_deleted=True)
    assert second == first
    assert compute_calls["n"] == 1, "fresh cache hit must not recompute"

    # Status endpoint reports the cache entry.
    status = serve_module.api_model_efficiency_cache_status()
    assert any(e["window_hours"] == 24 and e["include_deleted"] is True for e in status["entries"])
    assert status["refresh_interval_seconds"] == 300

    # Force-refresh endpoint rebuilds the cache for the same window.
    # Restore real refresh path for the force-refresh API.
    monkeypatch.setattr(
        serve_module.ModelEfficiencyCache,
        "_refresh_all",
        serve_module._BackgroundPayloadCache._refresh_all,
    )
    refreshed = serve_module.api_model_efficiency_refresh(window_hours=24, include_deleted=True)
    assert refreshed["window_hours"] == 24
    assert refreshed["elapsed_seconds"] >= 0
    assert refreshed["refreshed_at"]
    assert compute_calls["n"] >= 2

    # All-windows refresh also works.
    refreshed_all = serve_module.api_model_efficiency_refresh(include_deleted=False)
    assert "refreshed_at" in refreshed_all
    serve_module.ModelEfficiencyCache.reset_for_tests()


def test_payload_cache_ttl_and_stale_refresh(tmp_path, serve_module, monkeypatch):
    """Non-default windows must not freeze forever after the first seed."""
    import time
    from datetime import datetime, timedelta, timezone

    serve_module.ModelEfficiencyCache.reset_for_tests()
    monkeypatch.setattr(
        serve_module.ModelEfficiencyCache,
        "_refresh_all",
        lambda self: {"skipped": "test"},
    )

    now = db._utcnow()
    db.start_run("sess-ttl-1", model="gpt-5.4", platform="cli")
    db.record_llm_call("sess-ttl-1", now, "gpt-5.4", "openai-codex", 1000, 200, 0.01, 120)
    db.end_run("sess-ttl-1", "ok")

    cache = serve_module.ModelEfficiencyCache.instance()
    monkeypatch.setattr(cache, "DEFAULT_REFRESH_SECONDS", 1)

    compute_calls = {"n": 0}
    original = serve_module._compute_model_efficiency_rows

    def counting_compute(*args, **kwargs):
        compute_calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(serve_module, "_compute_model_efficiency_rows", counting_compute)

    first = cache.get_rows(window_hours=3, limit=50, include_deleted=True)
    assert compute_calls["n"] == 1
    assert any(row["model"] == "gpt-5.4" for row in first)

    # Fresh hit: no recompute.
    assert cache.get_rows(window_hours=3, limit=50, include_deleted=True) == first
    assert compute_calls["n"] == 1

    # Force the entry past TTL.
    key = cache.cache_key(window_hours=3, include_deleted=True, limit=50)
    stale_at = (datetime.now(timezone.utc) - timedelta(seconds=5)).isoformat()
    with cache._cond:
        cache._conn.execute(
            "UPDATE model_efficiency_cache SET built_at = ? WHERE cache_key = ?",
            (stale_at, str(key)),
        )

    # Stale hit serves previous payload immediately, then async refresh recompute.
    stale_served = cache.get_rows(window_hours=3, limit=50, include_deleted=True)
    assert stale_served == first
    deadline = time.time() + 2.0
    while compute_calls["n"] < 2 and time.time() < deadline:
        time.sleep(0.05)
    assert compute_calls["n"] >= 2, "stale hit should kick async recompute"
    serve_module.ModelEfficiencyCache.reset_for_tests()


def test_model_efficiency_refresh_while_base_refreshing(tmp_path, serve_module, monkeypatch):
    """Per-key refresh must still compute while base ``_refresh_all`` holds ``_refreshing``.

    ``_BackgroundPayloadCache._refresh_all`` sets ``self._refreshing`` then calls
    ``refresh(**kwargs)`` for every default key. A local guard on that flag would
    turn every legitimate per-key refresh into a silent no-op.
    """
    serve_module.ModelEfficiencyCache.reset_for_tests()
    cache = serve_module.ModelEfficiencyCache.instance()

    now = db._utcnow()
    db.start_run("sess-reentrant-1", model="gpt-5.4", platform="cli")
    db.record_llm_call("sess-reentrant-1", now, "gpt-5.4", "openai-codex", 1000, 200, 0.01, 120)
    db.record_tool_call("sess-reentrant-1", now, "search_files", True, 100)
    db.end_run("sess-reentrant-1", "ok")

    compute_calls = {"n": 0}
    original = serve_module._compute_model_efficiency_rows

    def counting_compute(*args, **kwargs):
        compute_calls["n"] += 1
        return original(*args, **kwargs)

    monkeypatch.setattr(serve_module, "_compute_model_efficiency_rows", counting_compute)

    try:
        # Simulate the base-class background loop holding the flag.
        cache._refreshing = True
        result = cache.refresh(window_hours=24, include_deleted=True, limit=50)
        assert "skipped" not in result, result
        assert result.get("window_hours") == 24
        assert compute_calls["n"] >= 1, "per-key refresh must still compute rows"
        # Payload must have been written despite _refreshing=True.
        cached = cache.get_rows(window_hours=24, limit=50, include_deleted=True)
        assert isinstance(cached, list)
        assert any(r.get("model") == "gpt-5.4" for r in cached)
    finally:
        cache._refreshing = False
        serve_module.ModelEfficiencyCache.reset_for_tests()


def test_model_efficiency_sql_uses_window_filter(tmp_path, serve_module, monkeypatch):
    """DISTINCT JOIN must window-bound tool attribution and accept visibility params.

    Regression coverage for two bugs:
    1. ``WHERE lc.ts >= {since_clause}`` double-predicate (always empty).
    2. Passing non-empty ``visible_params`` into a placeholder-less subquery
       (``sqlite3.ProgrammingError`` when Hermes session metadata is available).
    """
    from datetime import timedelta

    serve_module.ModelEfficiencyCache.reset_for_tests()

    now_dt = datetime.now(timezone.utc)
    old_dt = now_dt - timedelta(hours=48)
    now = now_dt.isoformat()
    old_ts = old_dt.isoformat()

    db.start_run("sess-old-1", model="gpt-4", platform="cli")
    db.record_llm_call("sess-old-1", old_ts, "gpt-4", "openai", 1000, 200, 0.02, 150)
    db.record_tool_call("sess-old-1", old_ts, "search_files", True, 100)
    db.end_run("sess-old-1", "ok")

    db.start_run("sess-new-1", model="gpt-5.4", platform="cli")
    db.record_llm_call("sess-new-1", now, "gpt-5.4", "openai-codex", 2000, 400, 0.04, 200)
    db.record_tool_call("sess-new-1", now, "search_files", True, 120)
    db.end_run("sess-new-1", "ok")

    # Non-empty visibility set + metadata_available forces visible_params to be
    # non-empty on the main query (and used to crash the DISTINCT JOIN).
    monkeypatch.setattr(
        serve_module,
        "_active_hermes_session_ids",
        lambda: ({"sess-new-1", "sess-old-1"}, True),
    )

    captured = []
    original_rows = serve_module._rows

    def capturing_rows(sql, params=()):
        captured.append((sql, params))
        return original_rows(sql, params)

    monkeypatch.setattr(serve_module, "_rows", capturing_rows)

    try:
        rows = serve_module._compute_model_efficiency_rows(
            window_hours=24, limit=50, include_deleted=False
        )

        models = {r["model"] for r in rows}
        assert "gpt-5.4" in models
        assert "gpt-4" not in models, "out-of-window session must be excluded"

        new_row = next(r for r in rows if r["model"] == "gpt-5.4")
        assert int(new_row["tool_calls"]) >= 1, (
            "in-window session must keep tool attribution via DISTINCT JOIN"
        )

        distinct = next(
            (
                (sql, params)
                for sql, params in captured
                if "DISTINCT tc.session_id" in sql and "JOIN llm_calls" in sql
            ),
            None,
        )
        assert distinct is not None, "DISTINCT JOIN SQL not found"
        sql, params = distinct
        # Bare predicate splice — not ``WHERE lc.ts >= lc.ts >= …``.
        assert "WHERE lc.ts >= lc.ts >=" not in sql
        assert "WHERE lc.ts >=" in sql or "WHERE  lc.ts >=" in sql
        # Placeholder-less subquery must not receive bindings.
        assert params in ((), [], None) or len(params) == 0, params
    finally:
        serve_module.ModelEfficiencyCache.reset_for_tests()


# ---------------------------------------------------------------------------
# Atomic write parity (issue #135)
# ---------------------------------------------------------------------------


def test_atomic_write_text_parity_with_plugin(serve_module, tmp_path):
    """serve.py's duplicated _atomic_write_text must behave like the plugin's
    pricing_refresh._atomic_write_text: content round-trip, mode preservation, symlink
    following, temp cleanup. The standalone dashboard cannot import plugin
    code (two-surface rule), so parity is asserted behaviorally."""
    import hermes_telemetry.pricing_refresh as pricing_refresh

    helpers = (
        ("standalone", serve_module._atomic_write_text),
        ("plugin", pricing_refresh._atomic_write_text),
    )
    for name, helper in helpers:
        target = tmp_path / name / "budget.yaml"
        helper(target, "budgets: {}\n")
        assert target.read_text() == "budgets: {}\n"

        os.chmod(target, 0o640)
        helper(target, "budgets: {global: {daily_usd: 1.0}}\n")
        assert target.stat().st_mode & 0o777 == 0o640

        link = target.with_name("link.yaml")
        link.symlink_to(target)
        helper(link, "budgets: {global: {daily_usd: 2.0}}\n")
        assert link.is_symlink()
        assert "daily_usd: 2.0" in target.read_text()

        leftovers = [p.name for p in target.parent.iterdir() if p.name.endswith(".tmp")]
        assert leftovers == []


# Shared telemetry home visibility (issue #128)
# ---------------------------------------------------------------------------


def _seed_sessions_db(path: Path, sessions: list[tuple[str, int]]) -> None:
    """Create a real Hermes ``state.db`` at *path* with a ``sessions`` table
    holding ``(id, archived)`` rows. The shape mirrors
    ``hermes_state_common.SCHEMA_SQL`` (``id TEXT PRIMARY KEY``,
    ``archived INTEGER``) — the only columns this module reads for visibility.
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(path))
    conn.execute(
        "CREATE TABLE sessions ("
        "id TEXT PRIMARY KEY, archived INTEGER NOT NULL DEFAULT 0, "
        "auto_archived INTEGER NOT NULL DEFAULT 0, profile_name TEXT, "
        "started_at REAL)"
    )
    conn.executemany(
        "INSERT INTO sessions (id, archived) VALUES (?, ?)",
        [(sid, archived) for sid, archived in sessions],
    )
    conn.commit()
    conn.close()


def _serve_clause_params(module, col="session_id", include_deleted=False):
    """The session ids bound by the visibility clause.

    The set is bound as ONE JSON parameter (see the json_each note in
    ``_visible_sessions_clause``), so it is decoded back into the id set here.
    """
    _, params = module._visible_sessions_clause(col, include_deleted)
    if not params:
        return set()
    return set(json.loads(params[0]))


def _reload_serve_with_env(monkeypatch, hermes_home, telemetry_home):
    """Re-execute dashboard/serve.py with a custom HERMES_HOME /
    HERMES_TELEMETRY_HOME pair (both are read at import time)."""
    monkeypatch.setenv("HERMES_HOME", str(hermes_home))
    if telemetry_home is None:
        monkeypatch.delenv("HERMES_TELEMETRY_HOME", raising=False)
    else:
        monkeypatch.setenv("HERMES_TELEMETRY_HOME", str(telemetry_home))
    spec = importlib.util.spec_from_file_location("dashboard_serve_reloaded", _SERVE_PATH)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


# Shared telemetry home visibility (issue #128)
# ---------------------------------------------------------------------------


def test_visibility_single_profile_default_home(serve_module, tmp_path):
    """Default topology (no HERMES_TELEMETRY_HOME): the dashboard runs as the
    default profile, so the telemetry root == HERMES_HOME and only its state.db
    is scanned. #128 must not loosen single-profile behavior."""
    _seed_sessions_db(tmp_path / "state.db", [("sess-visible", 0), ("sess-archived", 1)])
    ids, available = serve_module._active_hermes_session_ids()
    assert available is True
    assert ids == {"sess-visible", "sess-archived"}


def test_visibility_default_profile_hidden_when_absent_from_state_db(serve_module, tmp_path):
    """A telemetry session whose id is in no profile state.db is soft-hidden
    (deleted in Hermes), not falsely shown."""
    _seed_sessions_db(tmp_path / "state.db", [("sess-present", 0)])
    params = _serve_clause_params(serve_module, "session_id", include_deleted=False)
    assert "sess-present" in params
    assert "sess-deleted" not in params


def test_visibility_shared_home_default_profile_running(tmp_path, monkeypatch):
    """#128 shared topology, dashboard run as the default profile:
    HERMES_TELEMETRY_HOME == HERMES_HOME. The telemetry root is ~/.hermes and
    every ``profiles/*/`` state.db must be scanned, not just the root."""
    root = tmp_path / "shared"
    _seed_sessions_db(root / "state.db", [("sess-primary", 0)])
    _seed_sessions_db(root / "profiles/alpha/state.db", [("sess-alpha", 0)])
    _seed_sessions_db(root / "profiles/beta/state.db", [("sess-beta", 0)])

    module = _reload_serve_with_env(monkeypatch, hermes_home=root, telemetry_home=root)

    ids, available = module._active_hermes_session_ids()
    assert available is True
    assert ids == {"sess-primary", "sess-alpha", "sess-beta"}
    assert {"sess-primary", "sess-alpha", "sess-beta"} <= _serve_clause_params(module)


def test_visibility_shared_home_named_profile_running(tmp_path, monkeypatch):
    """#128 shared topology, dashboard run as a NAMED profile: HERMES_HOME is
    <root>/profiles/<named>, but the telemetry root is <root>. The scan must
    reach the root home and every sibling profile — the case the old
    ``HERMES_HOME / "profiles"`` branch silently missed."""
    root = tmp_path / "shared"
    _seed_sessions_db(root / "state.db", [("sess-default", 0)])  # root, not under HERMES_HOME
    _seed_sessions_db(root / "profiles/alpha/state.db", [("sess-alpha", 0)])
    _seed_sessions_db(root / "profiles/named/state.db", [("sess-named", 0)])

    module = _reload_serve_with_env(
        monkeypatch,
        hermes_home=root / "profiles" / "named",
        telemetry_home=root,
    )

    ids, available = module._active_hermes_session_ids()
    assert available is True
    # Root + siblings + the running named profile — all three.
    assert ids == {"sess-default", "sess-alpha", "sess-named"}


def test_visibility_keeps_archived_sessions(serve_module, tmp_path):
    """Per the #128 triage, archived sessions (archived=1) are a soft UI flag,
    not a deletion — they stay visible."""
    _seed_sessions_db(tmp_path / "state.db", [("sess-active", 0), ("sess-archived", 1)])
    ids, available = serve_module._active_hermes_session_ids()
    assert available is True
    assert {"sess-active", "sess-archived"} <= ids


def test_visibility_degrades_open_when_no_state_db(serve_module, tmp_path):
    """No readable state.db anywhere: must not hide rows (1=1), matching the
    existing 'no metadata' degrade path."""
    clause, params = serve_module._visible_sessions_clause("session_id", False)
    assert clause == "1=1"
    assert params == []


def test_visibility_binds_one_parameter_for_large_session_set(serve_module, tmp_path):
    """A shared home can union every profile's full history, exceeding SQLite's
    999-variable limit (#128). The id set is bound as ONE JSON parameter and
    expanded inside SQLite via ``json_each``, so the statement binds a single
    variable no matter how many ids the set holds.

    The previous chunked IN-list bound one variable PER ID, so a set of 1300 ids
    raised "too many SQL variables" on a build with the pre-3.32 limit of 999.
    """
    many = [(f"sess-{i:04d}", 0) for i in range(1300)]
    _seed_sessions_db(tmp_path / "state.db", many)

    ids, available = serve_module._active_hermes_session_ids()
    assert available is True
    assert ids == {sid for sid, _ in many}

    clause, params = serve_module._visible_sessions_clause("session_id", False)
    # ONE bound parameter for the whole set — this is the regression guard and
    # it holds on every SQLite build.
    assert len(params) == 1
    assert set(json.loads(params[0])) == {sid for sid, _ in many}

    # And the clause executes against the real id set.
    conn = sqlite3.connect(":memory:")
    try:
        conn.execute("CREATE TABLE t(session_id TEXT)")
        conn.executemany("INSERT INTO t(session_id) VALUES (?)", [(sid,) for sid, _ in many])
        count = conn.execute(f"SELECT COUNT(*) FROM t WHERE {clause}", params).fetchone()[0]
        assert count == 1300
    finally:
        conn.close()


@pytest.mark.skipif(
    not hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"),
    reason="Connection.setlimit / SQLITE_LIMIT_VARIABLE_NUMBER need Python 3.11+",
)
def test_visibility_executes_under_the_old_999_variable_limit(serve_module, tmp_path):
    """The clause must execute when the connection enforces the pre-3.32
    999-variable limit — the limit that the chunked IN-list hit."""
    many = [(f"sess-{i:04d}", 0) for i in range(1300)]
    _seed_sessions_db(tmp_path / "state.db", many)

    clause, params = serve_module._visible_sessions_clause("session_id", False)

    conn = sqlite3.connect(":memory:")
    try:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        conn.execute("CREATE TABLE t(session_id TEXT)")
        conn.executemany("INSERT INTO t(session_id) VALUES (?)", [(sid,) for sid, _ in many])
        count = conn.execute(f"SELECT COUNT(*) FROM t WHERE {clause}", params).fetchone()[0]
        assert count == 1300
    finally:
        conn.close()


@pytest.mark.skipif(
    not hasattr(sqlite3, "SQLITE_LIMIT_VARIABLE_NUMBER"),
    reason="Connection.setlimit / SQLITE_LIMIT_VARIABLE_NUMBER need Python 3.11+",
)
def test_visibility_two_clauses_in_one_statement_stay_under_limit(serve_module, tmp_path):
    """Several dashboard queries bind TWO visibility clauses in one statement
    (e.g. the runs and the tool_calls halves of one summary). Two clauses must
    still fit under the 999-variable limit."""
    many = [(f"sess-{i:04d}", 0) for i in range(1300)]
    _seed_sessions_db(tmp_path / "state.db", many)

    clause_a, params_a = serve_module._visible_sessions_clause("r.session_id", False)
    clause_b, params_b = serve_module._visible_sessions_clause("tc.session_id", False)

    conn = sqlite3.connect(":memory:")
    try:
        conn.setlimit(sqlite3.SQLITE_LIMIT_VARIABLE_NUMBER, 999)
        conn.execute("CREATE TABLE runs (session_id TEXT)")
        conn.execute("CREATE TABLE tool_calls (session_id TEXT)")
        conn.executemany("INSERT INTO runs(session_id) VALUES (?)", [(sid,) for sid, _ in many])
        conn.executemany(
            "INSERT INTO tool_calls(session_id) VALUES (?)", [(sid,) for sid, _ in many]
        )
        count = conn.execute(
            "SELECT COUNT(*) FROM runs r JOIN tool_calls tc "
            f"ON tc.session_id = r.session_id WHERE {clause_a} AND {clause_b}",
            [*params_a, *params_b],
        ).fetchone()[0]
        assert count == 1300
    finally:
        conn.close()


def test_visibility_missing_state_db_is_skipped_not_fatal(tmp_path, monkeypatch):
    """A profile dir whose state.db is missing must not abort the scan
    (fail-open per home); readable homes still contribute their ids."""
    root = tmp_path / "shared"
    _seed_sessions_db(root / "state.db", [("sess-present", 0)])  # readable root
    _seed_sessions_db(root / "profiles/beta/state.db", [("sess-beta", 0)])
    # alpha exists as a dir but has no state.db -> skipped, not an error
    (root / "profiles" / "alpha").mkdir(parents=True, exist_ok=True)
    module = _reload_serve_with_env(monkeypatch, hermes_home=root, telemetry_home=root)

    ids, available = module._active_hermes_session_ids()
    assert available is True
    assert ids == {"sess-present", "sess-beta"}


def test_visibility_relative_telemetry_home_reads_state_db(tmp_path, monkeypatch):
    """A relative HERMES_TELEMETRY_HOME must still be scanned. ``Path.as_uri()``
    raises ValueError on a relative path, which the per-home ``sqlite3.Error``
    guard does not catch, so the visibility filter must resolve the path before
    building the read-only URI."""
    _seed_sessions_db(tmp_path / "shared" / "state.db", [("sess-root", 0)])
    _seed_sessions_db(tmp_path / "shared" / "profiles/alpha/state.db", [("sess-alpha", 0)])
    monkeypatch.chdir(tmp_path)
    module = _reload_serve_with_env(
        monkeypatch, hermes_home=Path("shared"), telemetry_home=Path("shared")
    )

    ids, available = module._active_hermes_session_ids()
    assert available is True
    assert ids == {"sess-root", "sess-alpha"}
