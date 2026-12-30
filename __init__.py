"""hermes-telemetry plugin — observability for Hermes Agent.

Captures tokens, cost, latency, and tool calls per session and cron job.
Persists to local SQLite. Exposes /stats slash command.

All telemetry capture goes through hooks; zero agent-visible surface except /stats.
Errors are caught silently — telemetry never takes down a session.
"""

from __future__ import annotations

__version__ = "0.11.0"

import json
import logging
import os
import re
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Approximate token store for pre_api_request → post_api_request correlation
# ---------------------------------------------------------------------------
_approx_store: dict[tuple, int] = {}
_approx_lock = threading.Lock()

# ---------------------------------------------------------------------------
# One-time warning set: tracks providers already warned about estimated usage.
# Used in post_api_request to avoid repeating the Nous Portal probe warning.
# ---------------------------------------------------------------------------
_nous_estimated_warned: set = set()

# Free→paid transition alerts (issue #16).
# Maps session_id → (model, cost_usd) for the first paid call after a series
# of $0 calls on the same (model, provider). Injected into context by
# pre_llm_call and cleared immediately after injection so it fires only once.
_pending_free_paid_alerts: dict[str, tuple[str, float]] = {}
_pending_free_paid_lock = threading.Lock()

# Model-unavailable alerts (issue #43).
# Maps session_id → (model, provider, error_code, occurrences) for the latest
# 404 (or other "model removed") error captured by the api_request_error hook.
# Injected into context by pre_llm_call exactly once per session, then cleared.
_pending_model_unavailable_alerts: dict[str, tuple[str, str, int, int]] = {}
_pending_model_unavailable_lock = threading.Lock()

# Characters per token estimate (used when usage=None)
_CHARS_PER_TOKEN = 4

# ---------------------------------------------------------------------------
# Pricing-snapshot capture throttle (v14). get_pricing_entry (Hermes core) can
# do network I/O for custom endpoints, so we resolve+snapshot a given
# (provider, model) at most once per _PRICING_SNAPSHOT_TTL_S per process. DB-side
# change detection dedupes rows regardless; this just bounds the work.
# ---------------------------------------------------------------------------
_PRICING_SNAPSHOT_TTL_S = 6 * 60 * 60  # 6 hours
_pricing_snapshot_seen: dict[tuple[str, str], float] = {}
_pricing_snapshot_lock = threading.Lock()

# ---------------------------------------------------------------------------
# Failure-ledger retention (issue #137). llm_call_errors is append-only, so a
# retry storm grows it without bound; rows older than the retention policy
# (db.get_error_retention_days) are pruned once at plugin load and then at most
# once per _ERROR_PRUNE_INTERVAL_S per process from the api_request_error
# handler — never from pre_tool_call (the hot path, issue #104). The throttle
# slot is claimed under the lock BEFORE the DELETE runs, so concurrent hook
# threads (Hermes dispatches each callback on its own thread) cannot stampede
# the DB. The DELETE itself runs with a short busy_timeout (db.py), so a
# contended DB (cron + gateway) skips the prune quietly instead of stalling
# register() for the 30s connection default. The slot is claimed optimistically
# for 24h; on a skip or failure it is pulled back to _ERROR_PRUNE_RETRY_S so
# the prune is retried in an hour, not a day.
# ---------------------------------------------------------------------------
_ERROR_PRUNE_INTERVAL_S = 24 * 60 * 60
_ERROR_PRUNE_RETRY_S = 60 * 60
_error_prune_next_at: float | None = None  # time.monotonic() before which a prune is skipped
_error_prune_lock = threading.Lock()


def _maybe_prune_error_ledger(log: logging.Logger, force: bool = False) -> None:
    """Prune the failure ledger if the throttle allows. Never raises."""
    global _error_prune_next_at
    now = time.monotonic()
    with _error_prune_lock:
        if not force and _error_prune_next_at is not None and now < _error_prune_next_at:
            return
        _error_prune_next_at = now + _ERROR_PRUNE_INTERVAL_S
    failed = False
    try:
        from . import db

        days = db.get_error_retention_days()
        if days <= 0:
            return
        deleted = db.prune_llm_call_errors(db._get_conn(), days)
        if deleted:
            log.info("pruned %d llm_call_errors row(s) older than %d day(s)", deleted, days)
    except sqlite3.OperationalError as exc:
        failed = True
        msg = str(exc).lower()
        if "locked" in msg or "busy" in msg:
            log.info("llm_call_errors prune skipped (database busy); retrying in 1h")
        else:
            log.error("llm_call_errors prune failed: %s", exc)
    except Exception as exc:
        failed = True
        log.error("llm_call_errors prune failed: %s", exc)
    if failed:
        with _error_prune_lock:
            _error_prune_next_at = time.monotonic() + _ERROR_PRUNE_RETRY_S


# ---------------------------------------------------------------------------
# Cron session ID regex
# ---------------------------------------------------------------------------
CRON_SESSION_RE = re.compile(r"^cron_(?P<job_id>.+)_\d{8}_\d{6}$")
# If this test breaks, Hermes changed the cron session_id format — check cron/scheduler.py


def _setup_log_file() -> None:
    from . import paths

    # Log lives beside the DB, under the telemetry home (HERMES_TELEMETRY_HOME >
    # HERMES_HOME > ~/.hermes) — see paths.py.
    log_dir = paths.get_telemetry_home()
    log_dir.mkdir(parents=True, exist_ok=True)
    log_file = log_dir / "telemetry.log"

    fh = logging.FileHandler(str(log_file))
    fh.setLevel(logging.DEBUG)
    fh.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s %(message)s"))
    plugin_logger = logging.getLogger("hermes_telemetry")
    plugin_logger.addHandler(fh)
    plugin_logger.setLevel(logging.DEBUG)
    plugin_logger.propagate = False


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _try_pricing_refresh(log: logging.Logger) -> None:
    """Refresh pricing from remote sources once per 24h.

    Uses a sentinel file (<telemetry home>/.pricing_refresh) to track
    last refresh time. Safe to call on every plugin load.
    """
    import time as _time

    from . import paths

    sentinel = paths.get_telemetry_home() / ".pricing_refresh"
    ttl = 86400  # 24h
    try:
        if sentinel.exists():
            elapsed = _time.time() - sentinel.stat().st_mtime
            if elapsed < ttl:
                return
        from . import pricing, pricing_refresh

        # refresh_pricing returns (changes, manual_overrides).
        changes, _overrides = pricing_refresh.refresh_pricing()
        if changes:
            log.info("pricing auto-refreshed: %d model(s) updated", len(changes))
            # Drop the in-process pricing cache so the new prices are picked up
            # immediately — no gateway restart needed.
            pricing.reload_custom_pricing()
        else:
            log.debug("pricing auto-refresh: no changes")
        sentinel.touch()
    except Exception as exc:
        log.warning("pricing auto-refresh failed (non-fatal): %s", exc)


def _extract_cron_job_id(session_id: str, platform: str) -> str | None:
    """Extract the job ID from a cron session ID.

    Cron session IDs have the format: cron_{job_id}_{YYYYMMDD_HHMMSS}
    (see cron/scheduler.py:1392 in hermes-agent source).
    Uses CRON_SESSION_RE for robust parsing — logs a warning if the format
    doesn't match so that format changes are immediately visible.
    """
    if platform != "cron":
        return None
    m = CRON_SESSION_RE.match(session_id)
    if m:
        return m.group("job_id")
    logger.warning(
        "hermes-telemetry: platform='cron' but session_id %r doesn't match expected "
        "format cron_{job_id}_{YYYYMMDD_HHMMSS} — cron_job_id will be NULL. "
        "If this recurs, check cron/scheduler.py in hermes-agent.",
        session_id,
    )
    return None


def _is_tool_ok(result: Any, tool_name: str = "") -> bool:
    """Classify a tool result string; fallback for Hermes builds with no ``status``.

    Approximates core's own derivation (``model_tools._tool_result_observer_fields`` /
    ``agent.display._detect_tool_failure``): a truthy ``error`` fails, the
    ``terminal`` tool fails on a non-zero ``exit_code`` (its result always
    carries ``"error": null``), and ``success is False`` fails. The mere
    presence of an ``error`` key is NOT a failure (#120).
    """
    if not isinstance(result, str):
        return True
    try:
        parsed = json.loads(result)
    except (json.JSONDecodeError, ValueError):
        return True
    if not isinstance(parsed, dict):
        return True
    if parsed.get("error"):
        return False
    if tool_name == "terminal":
        exit_code = parsed.get("exit_code")
        if exit_code is not None and exit_code != 0:
            return False
    return parsed.get("success") is not False


# ---------------------------------------------------------------------------
# Throttled error logging for the hot-path hooks
# ---------------------------------------------------------------------------
# pre_tool_call / post_tool_call / pre_llm_call fire on every tool call, and a
# failing hook used to log (and lock) once per call, amplifying itself under
# exactly the conditions where logging is most expensive. Emit at most once
# per (prefix, exception class) per interval, reporting how many occurrences
# were suppressed on the next emit.
#
# Deliberately NOT 60s: the Hermes core's own hook-timeout suppression window
# (_HOOK_TIMEOUT_SUPPRESSION_SECONDS in hermes_cli/plugins_dispatch.py) is 60s;
# equal windows would beat against each other and make the suppressed count
# meaningless.
_HOOK_ERROR_LOG_INTERVAL_S = 300.0
_hook_error_log_state: dict[tuple[str, str], tuple[float, int]] = {}
_hook_error_log_lock = threading.Lock()


def _throttled_error(prefix: str, exc: BaseException) -> None:
    """Log a hot-path hook failure at most once per interval.

    The state key is (prefix, exception class) so a *different* failure raised
    inside the window is surfaced immediately instead of being swallowed by
    the previous one's suppression.

    The failure *message* is deliberately not part of the key: two
    ``sqlite3.OperationalError``s with different causes (``database is locked``
    vs ``no such column: x``) share one key, so the second stays silent for up
    to the interval where it used to be immediate. Keying on ``str(exc)`` would
    let arbitrary message text grow this dict without bound, so the silence is
    the chosen trade, not an oversight.

    The ceiling is per plugin instance, not per process: this dict is
    module-level, and Hermes keys a plugin manager — with its own imported
    plugin submodules — per resolved Hermes home, so a process serving N
    profiles holds N copies and emits at most N times per interval.
    """
    now = time.monotonic()
    key = (prefix, type(exc).__name__)
    with _hook_error_log_lock:
        entry = _hook_error_log_state.get(key)
        if entry is not None and (now - entry[0]) < _HOOK_ERROR_LOG_INTERVAL_S:
            _hook_error_log_state[key] = (entry[0], entry[1] + 1)
            return
        suppressed = entry[1] if entry is not None else 0
        elapsed = (now - entry[0]) if entry is not None else 0.0
        _hook_error_log_state[key] = (now, 0)
    log = logging.getLogger("hermes_telemetry")
    if suppressed:
        log.error(
            "%s: %s (+%d occurrences suppressed in the last %.0fs)",
            prefix,
            exc,
            suppressed,
            elapsed,
        )
    else:
        log.error("%s: %s", prefix, exc)


def _failed_request_model(request: Any, api_kwargs: Any, model: str) -> str:
    """Model id the FAILED request actually asked for (api_request_error).

    The live host sends the request body nested —
    ``request={"method": "POST", "body": {...api kwargs...}}`` — built by
    ``agent/api_request_hooks.py::_api_request_payload_for_hook``. Older hosts
    sent those kwargs flat as ``api_kwargs`` (the name this handler's signature
    still carries). Read both, then fall back to the top-level ``model`` kwarg,
    which the emitter always sets — so the id is never lost.
    """
    body = request.get("body") if isinstance(request, dict) else None
    for source in (api_kwargs, request, body):
        if isinstance(source, dict):
            req_model = str(source.get("model") or "")
            if req_model:
                return req_model
    return str(model or "")


def register(ctx) -> None:  # noqa: ANN001
    _setup_log_file()
    tele_log = logging.getLogger("hermes_telemetry")

    from . import budget, core_pricing, db, moa, pricing, setup_wizard, stats

    # ------------------------------------------------------------------
    # Runtime mode: enforce (default) keeps today's guardrails; observe is
    # opt-in telemetry-only. Missing get_config (older Hermes) → enforce so
    # upgrades never silently drop blocking.
    # ------------------------------------------------------------------
    get_config = getattr(ctx, "get_config", None)
    raw_mode = get_config("mode", default="enforce") if callable(get_config) else "enforce"
    # Normalise first so lists/dicts/None in YAML can't raise TypeError on
    # the set membership check — anything unrecognised falls back to enforce.
    mode = str(raw_mode).strip().lower()
    if mode not in {"observe", "enforce"}:
        tele_log.warning("invalid telemetry mode %r; falling back to enforce", raw_mode)
        mode = "enforce"
    enforce_budget = mode == "enforce"
    budget.set_enforcement_mode(mode)
    tele_log.info("hermes-telemetry mode=%s", mode)

    # ------------------------------------------------------------------
    # Start budget file watcher (hot-reload on budget.yaml changes).
    # Always on — the watcher only reloads config; it never enforces.
    # ------------------------------------------------------------------
    budget.start_budget_watcher()

    # ------------------------------------------------------------------
    # Auto-refresh pricing from remote sources (once per 24h)
    # ------------------------------------------------------------------
    _try_pricing_refresh(tele_log)

    # ------------------------------------------------------------------
    # Backward-compat backfill: seed known_free_models for users upgrading
    # from pre-v5 installs who have subscription or zero-price models in
    # their pricing.yaml but no persisted rows yet (INSERT OR IGNORE — safe
    # to call on every load; only new rows cost anything).
    # ------------------------------------------------------------------
    try:
        _free_models = pricing.get_known_free_models()
        if _free_models:
            _n = db.backfill_known_free_models(_free_models)
            if _n:
                tele_log.info("backfilled %d known-free model(s) for free→paid alert", _n)
    except Exception as exc:
        tele_log.error("known_free_models backfill failed: %s", exc)

    # Failure-ledger retention: one prune per plugin load (issue #137).
    _maybe_prune_error_ledger(tele_log, force=True)

    # ------------------------------------------------------------------
    # on_session_start
    # Fired once per new session.
    # kwargs: session_id, model, platform
    # ------------------------------------------------------------------
    def on_session_start(session_id: str = "", model: str = "", platform: str = "", **_kw) -> None:
        try:
            cron_job_id = _extract_cron_job_id(session_id, platform)
            db.start_run(
                session_id=session_id,
                model=model,
                platform=platform,
                cron_job_id=cron_job_id,
                profile=getattr(ctx, "profile_name", None),
            )
            tele_log.debug(
                "session_start session=%s platform=%s cron_job=%s",
                session_id,
                platform,
                cron_job_id,
            )
        except Exception as exc:
            tele_log.error("on_session_start failed: %s", exc)

    ctx.register_hook("on_session_start", on_session_start)

    # ------------------------------------------------------------------
    # pre_api_request
    # Fired before each individual API call.
    # We stash approx_input_tokens so post_api_request can use it as a
    # fallback estimate when usage=None.
    # kwargs: session_id, api_call_count, approx_input_tokens, ...
    # ------------------------------------------------------------------
    def pre_api_request(
        session_id: str = "",
        api_call_count: int = 0,
        approx_input_tokens: int = 0,
        **_kw,
    ) -> None:
        with _approx_lock:
            _approx_store[(session_id, api_call_count)] = approx_input_tokens

    ctx.register_hook("pre_api_request", pre_api_request)

    # ------------------------------------------------------------------
    # post_api_request  ← PRIMARY source for tokens/cost/latency
    # Fired after each individual API call within a turn.
    # kwargs: session_id, model, provider, api_duration (seconds),
    #         usage (dict with input_tokens/output_tokens or None),
    #         api_call_count, assistant_content_chars,
    #         task_id, turn_id, api_request_id (persisted since v18 — see
    #         ONBOARDING.md § Turn identity)
    # ------------------------------------------------------------------
    def post_api_request(
        session_id: str = "",
        model: str = "",
        provider: str = "",
        base_url: str = "",
        api_mode: str = "",
        api_duration: float = 0.0,
        usage: dict | None = None,
        response_model: str | None = None,
        api_call_count: int = 0,
        assistant_content_chars: int = 0,
        task_id: str = "",
        turn_id: str = "",
        api_request_id: str = "",
        **_kw,
    ) -> None:
        try:
            effective_model = response_model or model or ""

            # MoA (Mixture-of-Agents) virtual provider. Hermes reports
            # provider="moa" and model="<preset name>", but usage/response_model
            # belong to the preset's *aggregator* (the acting model). Resolve
            # the preset so the call is priced and attributed under the
            # aggregator's REAL provider/model instead of the meaningless "moa"
            # label — otherwise the provider-aware pricing guard rejects the
            # aggregator's true rate as a provider_assumed fallback. Reference
            # models run through the auxiliary call_llm path (no hooks fire), so
            # their tokens stay untracked; moa_preset flags the row so surfaces
            # can show the recorded cost is a lower bound. See moa.py.
            moa_preset: str | None = None
            if moa.is_moa(provider):
                moa_preset = (model or "").strip() or None
                _preset = moa.resolve_preset(moa_preset or "")
                _agg_provider, _agg_model = moa.aggregator_from_preset(_preset)
                if _agg_provider:
                    provider = _agg_provider
                # response_model is the aggregator's real id; fall back to the
                # configured aggregator model (never the preset name) when the
                # response omits it.
                effective_model = response_model or _agg_model or effective_model

            # Always clean up the approx store for this call
            with _approx_lock:
                approx_in = _approx_store.pop((session_id, api_call_count), 0)

            if isinstance(usage, dict):
                tokens_in = int(usage.get("input_tokens") or 0)
                tokens_out = int(usage.get("output_tokens") or 0)
                cache_read_tok = int(usage.get("cache_read_tokens") or 0)
                cache_write_tok = int(usage.get("cache_write_tokens") or 0)
                reasoning_tok = int(usage.get("reasoning_tokens") or 0)
                estimated = False
            else:
                # usage=None: estimate from pre_api_request stash + response chars
                tele_log.debug(
                    "post_api_request: usage=None for session=%s — estimating from "
                    "approx_input_tokens=%d + assistant_content_chars=%d",
                    session_id,
                    approx_in,
                    assistant_content_chars,
                )
                tokens_in = approx_in
                tokens_out = int(assistant_content_chars / _CHARS_PER_TOKEN)
                cache_read_tok = 0
                cache_write_tok = 0
                reasoning_tok = 0
                estimated = True
                # One-time warning: fires the first time a Nous Portal call returns
                # usage=None so you don't have to grep logs to know your provider
                # isn't returning real usage data.
                prov_lower = (provider or "").lower()
                if "nous" in prov_lower and provider not in _nous_estimated_warned:
                    _nous_estimated_warned.add(provider)
                    tele_log.warning(
                        "hermes-telemetry: provider=%r returned usage=None — cost for "
                        "this session is ESTIMATED (not real). Run /stats providers to "
                        "see the real vs estimated breakdown. If this persists, budget "
                        "hard-verdicts will be degraded to soft (on_estimated.mode: "
                        "warn_only). To silence this warning, set mode: enforce.",
                        provider,
                    )

            full_usage = {
                "input_tokens": tokens_in,
                "output_tokens": tokens_out,
                "cache_read_tokens": cache_read_tok,
                "cache_write_tokens": cache_write_tok,
                "reasoning_tokens": reasoning_tok,
            }
            # Core-sourced snapshot (v14/v15), if one is already captured for
            # this exact (provider, model) pair: a local SQLite read, no
            # network. Outranks pricing.yaml/_DEFAULT_PRICING but not a
            # declared _subscription or the :free suffix rule — see
            # pricing._lookup_form and ONBOARDING.md § Pricing Engine.
            core_snapshot = db.get_latest_pricing_snapshot(provider, effective_model)
            core_price = pricing.snapshot_to_price(core_snapshot) if core_snapshot else None
            cost = pricing.estimate_cost(
                full_usage, effective_model, provider, core_price=core_price
            )
            # api_duration arrives from the wire (untrusted, like the
            # api_request_error path): a non-finite / non-numeric / missing
            # value costs the latency field (NULL), never the row (#160). A
            # finite but absurd value (negative, or beyond 24h) is also NULL:
            # a huge int overflows SQLite INTEGER and would drop the row, and
            # a negative one would skew AVG(latency_ms).
            try:
                latency_ms: int | None = int(float(api_duration) * 1000)
            except (TypeError, ValueError, OverflowError):
                latency_ms = None
            if latency_ms is not None and not 0 <= latency_ms <= 86_400_000:
                latency_ms = None

            # Provider-assumed pricing (issue #42): the cost is real spend, but it
            # used a source-ineligible (OpenRouter) rate because no source-eligible
            # price existed for this provider. Flag the row so /stats and the
            # dashboard can surface it; estimate_cost already warned once. Only a
            # nonzero cost is meaningfully "assumed" — a $0 row (e.g. usage=None
            # with an empty stash) is not a pricing question, so don't flag it.
            provider_assumed = cost > 0.0 and pricing.is_provider_assumed(
                effective_model, provider, core_price=core_price
            )

            # Free→paid transition detection (issues #16/#32/#89).
            # Only models explicitly priced at input=0 AND output=0 (genuinely
            # free) are tracked. An unknown model at $0 is not "free by design",
            # and a paid model whose zero-token call happens to cost $0 (issue
            # #89) must not be recorded as free — otherwise its next real call
            # fires a false alert.
            # is_free_tier_transition also catches the id-change case, where a
            # provider drops a `:free` suffix (or renames the promo to its paid
            # base) so the paid call arrives under a different model id than the
            # `:free` row we recorded — e.g. nemotron-3-ultra:free → nemotron-3-ultra.
            if cost == 0.0 and pricing.is_free_model(
                effective_model, provider, core_price=core_price
            ):
                db.record_free_model(effective_model, provider)
            elif cost > 0.0 and (
                db.is_known_free_model(effective_model, provider)
                or db.is_free_tier_transition(effective_model, provider)
            ):
                # Persist for the dashboard free→paid widget, and arm the
                # one-shot notice ONLY when this call recorded a NEW flip.
                # record_free_paid_transition() returns True for exactly one
                # caller per (model, provider): the INSERT OR IGNORE is the
                # one-shot gate, and it also retires the known_free row that
                # armed the trigger (same transaction) so the trigger cannot
                # re-arm on the next paid call or the next session.
                is_new_flip = db.record_free_paid_transition(
                    effective_model, provider, session_id, cost
                )
                if is_new_flip:
                    with _pending_free_paid_lock:
                        _pending_free_paid_alerts[session_id] = (effective_model, cost)
                tele_log.info(
                    "free→paid transition detected: model=%r provider=%r cost=%.6f "
                    "session=%s new_flip=%s",
                    effective_model,
                    provider,
                    cost,
                    session_id,
                    is_new_flip,
                )

            db.record_llm_call(
                session_id=session_id,
                ts=_utcnow(),
                model=effective_model,
                provider=provider,
                tokens_in=tokens_in,
                tokens_out=tokens_out,
                cost_usd=cost,
                latency_ms=latency_ms,
                cache_read_tokens=cache_read_tok,
                cache_write_tokens=cache_write_tok,
                reasoning_tokens=reasoning_tok,
                estimated=estimated,
                provider_assumed=provider_assumed,
                moa_preset=moa_preset,
                # Turn identity (v18). Empty string is normalised to NULL by
                # the writer: a call the host could not attribute to a turn is
                # "unknown", not a turn literally named "".
                turn_id=turn_id or None,
                task_id=task_id or None,
                api_request_id=api_request_id or None,
                profile=getattr(ctx, "profile_name", None),
            )

            # Pricing snapshot (v14): capture the core-resolved tariff + provenance
            # for this (provider, model), throttled to ~once per TTL per process.
            # Own guard so a pricing failure never affects the call recorded above
            # or the agent turn. See ONBOARDING.md § Core-sourced pricing snapshots.
            if effective_model:
                _snap_key = (provider, effective_model)
                _snap_now = time.monotonic()
                _do_snapshot = False
                with _pricing_snapshot_lock:
                    _last = _pricing_snapshot_seen.get(_snap_key)
                    if _last is None or (_snap_now - _last) >= _PRICING_SNAPSHOT_TTL_S:
                        _pricing_snapshot_seen[_snap_key] = _snap_now
                        _do_snapshot = True
                if _do_snapshot:
                    try:
                        _snap, _resolved = core_pricing.resolve_with_fallback(
                            effective_model, provider, base_url
                        )
                        if _snap:
                            db.record_pricing_snapshot(
                                provider,
                                effective_model,
                                _snap,
                                base_url,
                                api_mode,
                                resolved_model=_resolved,
                            )
                    except Exception as _snap_exc:
                        tele_log.debug("pricing snapshot capture failed: %s", _snap_exc)
        except Exception as exc:
            tele_log.error("post_api_request hook failed: %s", exc)

    ctx.register_hook("post_api_request", post_api_request)

    # ------------------------------------------------------------------
    # api_request_error  — failure ledger (v18) + model-unavailable
    # detection (issue #43)
    # Fired by agent/conversation_loop.py at the moment of an API client
    # error. Two independent jobs:
    #   1. LEDGER (v18): record EVERY firing — any status, retryable or not —
    #      in llm_call_errors, before any filtering below.
    #   2. MODEL-UNAVAILABLE ALERT (issue #43): act ONLY on 404 (model
    #      removed/deprecated) so the user finds out when e.g. a `:free` promo
    #      ends and hermes-agent does not silently re-route. Higher status
    #      codes are observed but not surfaced here — they belong to other
    #      features.
    # PAYLOAD SHAPE — the load-bearing part. Verified against
    # agent/api_request_hooks.py::_invoke_api_request_error_hook: the error
    # text arrives NESTED as error={"type", "message"}, the request body as
    # request={"method", "body"} (the model id the request asked for lives in
    # body["model"]), and the duration as api_duration in SECONDS. There is NO
    # top-level error_type / error_message / api_kwargs / api_start_time. The
    # flat names are still declared, and still read as a fallback, so an older
    # host keeps working — but reading ONLY the flat names is exactly what made
    # this handler store an empty error_message for a live-shaped 404.
    # Other kwargs: session_id, task_id, turn_id, api_request_id,
    # api_call_count, status_code, retry_count, max_retries, retryable,
    # reason, model, provider.
    # ------------------------------------------------------------------
    def api_request_error(
        session_id: str = "",
        task_id: str = "",
        turn_id: str = "",
        api_request_id: str = "",
        api_call_count: int = 0,
        api_duration: float = 0.0,
        api_kwargs: dict | None = None,
        request: dict | None = None,
        error: dict | None = None,
        error_type: str = "",
        error_message: str = "",
        status_code: int | None = None,
        retry_count: int | None = None,
        max_retries: int | None = None,
        # None is the default on purpose: a payload that does not state
        # retryable has NOT said "not retryable", and the ledger records that
        # as NULL (see record_llm_call_error). Defaulting to True wrote a
        # classification the payload never made. (Found by a community
        # reviewer.)
        retryable: bool | None = None,
        reason: str = "",
        model: str = "",
        provider: str = "",
        **_kw,
    ) -> None:
        try:
            # Normalise the payload once, so the ledger below and the 404 alert
            # that follows can never disagree about what the failure said.
            # Nested first (the live shape), flat second (older host).
            err = error if isinstance(error, dict) else {}
            error_type = str(err.get("type") or error_type or "")
            error_message = str(err.get("message") or error_message or "")
            # api_duration arrives from the wire, so it is not trusted: a
            # non-finite float ("inf"/"nan") or a non-numeric string raised
            # OverflowError/ValueError at round()/float() here — ABOVE the
            # ledger's own try — and the outer handler swallowed it, so neither
            # the ledger row nor the 404 alert landed: the silent-failure class
            # this ledger exists to close. NULL is the honest value for a
            # duration we could not read. (Found by a community reviewer.)
            try:
                duration_ms = int(round(float(api_duration or 0) * 1000))
            except (TypeError, ValueError, OverflowError):
                duration_ms = None
            req_model = _failed_request_model(request, api_kwargs, model)

            # Per-attempt failure ledger (v18). Deliberately BEFORE the 404
            # filter: a 429/5xx/timeout/auth failure is exactly the class that
            # leaves no trace anywhere today. Own guard — a ledger write that
            # fails must not suppress the 404 alert path below.
            try:
                db.record_llm_call_error(
                    session_id=session_id,
                    ts=_utcnow(),
                    model=req_model,
                    provider=str(provider or ""),
                    status_code=status_code,
                    error_type=error_type,
                    error_message=error_message,
                    turn_id=turn_id or None,
                    task_id=task_id or None,
                    api_request_id=api_request_id or None,
                    api_call_count=api_call_count,
                    retry_count=retry_count,
                    max_retries=max_retries,
                    retryable=retryable,
                    reason=reason,
                    duration_ms=duration_ms,
                )
            except Exception as ledger_exc:
                tele_log.error("llm_call_errors write failed: %s", ledger_exc)

            # Retention (issue #137): AFTER the row above is written, throttled to
            # once per 24h per process, and self-guarded — it can never block or
            # lose the ledger write or the 404 alert path below.
            _maybe_prune_error_ledger(tele_log)

            if status_code != 404:
                return
            # Conservative filter: 404 must be non-retryable to count as a true
            # "model gone" signal. A retryable 404 (rare, but possible from a
            # routing proxy) gets surfaced in the upstream retry loop instead.
            # ``is not False``, not truthiness: the kwarg now defaults to None
            # so "the host did not say" reaches the ledger as NULL, and an
            # unknown must stay OUT of the alert path exactly as True did.
            # Testing truthiness here would fire the alert on every
            # unclassified 404 — a new regression introduced by the default
            # change itself. (Found by a community reviewer.)
            if retryable is not False:
                return

            # req_model was resolved above from the request body — what the
            # agent actually sent on the wire — falling back to the top-level
            # kwarg. Without an id there is nothing to alert on.
            if not req_model:
                tele_log.debug("api_request_error: status_code=404 with no model id — ignored")
                return

            # Resolve the provider: prefer the hook kwarg, else look up the
            # session's recorded provider (set by record_llm_call earlier in
            # the session). Empty string is acceptable — get_run may be None
            # for sessions that 404 on their very first API call.
            req_provider = str(provider or "")
            if not req_provider and session_id:
                try:
                    run = db.get_run(session_id)
                    if run:
                        req_provider = run.get("provider") or ""
                except Exception:
                    req_provider = ""

            # Truncate error_message to a sane bound so a verbose upstream
            # message doesn't bloat the row or the injected context.
            msg = (error_message or "")[:500]

            db.record_model_unavailable(req_model, req_provider, 404, msg)

            if session_id:
                with _pending_model_unavailable_lock:
                    # Upsert the in-memory pending entry: latest 404 wins for
                    # this session, occurrences mirrors the DB count after the
                    # record_model_unavailable upsert above.
                    row = db.get_model_unavailable(req_model, req_provider) or {}
                    occ = int(row.get("occurrences") or 1)
                    _pending_model_unavailable_alerts[session_id] = (
                        req_model,
                        req_provider,
                        404,
                        occ,
                    )

            tele_log.info(
                "model-unavailable 404 captured: model=%r provider=%r "
                "reason=%r retry_count=%s session=%s",
                req_model,
                req_provider,
                reason,
                retry_count,
                session_id,
            )
        except Exception as exc:
            tele_log.error("api_request_error hook failed: %s", exc)

    ctx.register_hook("api_request_error", api_request_error)

    # ------------------------------------------------------------------
    # post_tool_call
    # Fired after each tool execution.
    # kwargs: tool_name, result, duration_ms, session_id, task_id, args,
    #         tool_call_id, turn_id, api_request_id, status (ok/error/blocked/cancelled/timeout;
    #         absent on Hermes builds before ~2026-06-03), error_type,
    #         error_message, middleware_trace
    # ------------------------------------------------------------------
    def post_tool_call(
        tool_name: str = "",
        result: Any = None,
        duration_ms: int = 0,
        session_id: str = "",
        task_id: str = "",
        tool_call_id: str = "",
        turn_id: str = "",
        **_kw,
    ) -> None:
        try:
            # Hermes core passes the authoritative outcome as ``status``
            # ("ok" / "error" / "blocked" / "cancelled" / "timeout", see
            # agent/tool_executor.py). Anything other than "ok" is a failed
            # attempt (ok=0) and keeps its row.
            # keeps its row. Builds that predate the kwarg pass nothing, so
            # classify the result instead — never drop the row.
            status = _kw.get("status")
            ok = status == "ok" if status else _is_tool_ok(result, tool_name)
            db.record_tool_call(
                session_id=session_id,
                ts=_utcnow(),
                tool_name=tool_name,
                ok=ok,
                latency_ms=duration_ms,
                # v18: ties the tool row to its turn (and, when the host
                # provides one, to the exact tool_call_id the model emitted).
                turn_id=turn_id or None,
                tool_call_id=tool_call_id or None,
                profile=getattr(ctx, "profile_name", None),
            )
        except Exception as exc:
            _throttled_error("post_tool_call hook failed", exc)

    ctx.register_hook("post_tool_call", post_tool_call)

    # ------------------------------------------------------------------
    # subagent_start
    # Fired synchronously in Hermes' _build_child_agent BEFORE async
    # dispatch, so the parent→child edge is persisted before the child's
    # first post_api_request. Cost is attributed to the cron root at query
    # time (db.spend_by_scope), so this handler only records the raw edge.
    # kwargs: parent_session_id, parent_turn_id, parent_subagent_id,
    #         child_session_id, child_subagent_id, child_role, child_goal
    # ------------------------------------------------------------------
    def subagent_start(
        parent_session_id: str = "",
        parent_turn_id: str = "",
        parent_subagent_id: str = "",
        child_session_id: str = "",
        child_subagent_id: str = "",
        child_role: str = "",
        **_kw,
    ) -> None:
        try:
            if not child_session_id or not parent_session_id:
                return
            db.record_subagent_start(
                child_session_id=child_session_id,
                parent_session_id=parent_session_id,
                parent_turn_id=parent_turn_id or None,
                parent_subagent_id=parent_subagent_id or None,
                child_subagent_id=child_subagent_id or None,
                child_role=child_role or None,
                started_at=_utcnow(),
            )
        except Exception as exc:
            tele_log.error("subagent_start hook failed: %s", exc)

    ctx.register_hook("subagent_start", subagent_start)

    # ------------------------------------------------------------------
    # subagent_stop
    # Fired when a delegated subagent finishes. No token data here, but it
    # DOES carry child_session_id (verified against agent/subagents/results.py — the
    # in-repo doc claim that it does not is stale). We (1) log the proxy
    # tool_call row so subagent invocations stay visible in /stats, and
    # (2) finalize the delegation edge (stopped_at + child_status).
    # kwargs: parent_session_id, parent_turn_id, child_session_id,
    #         child_role, child_summary, child_status, duration_ms
    # ------------------------------------------------------------------
    def subagent_stop(
        parent_session_id: str = "",
        parent_turn_id: str = "",
        child_session_id: str = "",
        child_role: str = "",
        child_status: str = "",
        duration_ms: int = 0,
        **_kw,
    ) -> None:
        try:
            ok = child_status not in ("failed", "error", "interrupted", "timeout")
            db.record_tool_call(
                session_id=parent_session_id,
                ts=_utcnow(),
                tool_name="delegate_task/subagent",
                ok=ok,
                latency_ms=duration_ms,
                # v18: the proxy row belongs to the parent's turn that
                # delegated, so it groups with that turn's api calls. There is
                # no tool_call_id for a delegation — the model never emitted
                # one — so that column stays NULL here.
                turn_id=parent_turn_id or None,
                profile=getattr(ctx, "profile_name", None),
            )
            if child_session_id:
                db.record_subagent_stop(
                    child_session_id=child_session_id,
                    parent_session_id=parent_session_id,
                    child_status=child_status or None,
                    child_role=child_role or None,
                    stopped_at=_utcnow(),
                )
        except Exception as exc:
            tele_log.error("subagent_stop hook failed: %s", exc)

    ctx.register_hook("subagent_stop", subagent_stop)

    # ------------------------------------------------------------------
    # post_llm_call
    # Fired once per turn after the tool loop completes.
    # No token data here — we use it only to refresh session end time.
    # kwargs: session_id, model, platform
    # ------------------------------------------------------------------
    def post_llm_call(session_id: str = "", **_kw) -> None:
        try:
            db.end_run(session_id=session_id, status="running")
        except Exception as exc:
            tele_log.error("post_llm_call hook failed: %s", exc)

    ctx.register_hook("post_llm_call", post_llm_call)

    # ------------------------------------------------------------------
    # on_session_end
    # Fired at the end of every run_conversation() call.
    # kwargs: session_id, completed, interrupted, model, platform
    # ------------------------------------------------------------------
    def on_session_end(
        session_id: str = "",
        completed: bool = False,
        interrupted: bool = False,
        **_kw,
    ) -> None:
        try:
            if interrupted:
                status = "interrupted"
            elif completed:
                status = "ok"
            else:
                status = "error"
            db.end_run(session_id=session_id, status=status)
            tele_log.debug("session_end session=%s status=%s", session_id, status)
        except Exception as exc:
            tele_log.error("on_session_end hook failed: %s", exc)

    ctx.register_hook("on_session_end", on_session_end)

    # ------------------------------------------------------------------
    # on_session_finalize
    # Fired when the session is truly torn down (CLI atexit, gateway expiry).
    # kwargs: session_id, platform
    # ------------------------------------------------------------------
    def on_session_finalize(session_id: str | None = None, **_kw) -> None:
        if not session_id:
            return
        try:
            db.end_run(session_id=session_id, status="ok")
            tele_log.debug("session_finalize session=%s", session_id)
        except Exception as exc:
            tele_log.error("on_session_finalize hook failed: %s", exc)

    ctx.register_hook("on_session_finalize", on_session_finalize)

    # ------------------------------------------------------------------
    # pre_llm_call  — budget SOFT alerting + sender capture
    # This hook CANNOT abort a call (Hermes uses its return only for context
    # injection — see budget.py / ONBOARDING.md). We use it to (a) attach sender_id
    # to the run for per-sender budgets, and (b) inject a one-time-per-window
    # budget notice into the conversation. The hard tool-gate lives in
    # pre_tool_call below.
    # kwargs: session_id, sender_id, model, platform, user_message, is_first_turn
    # ------------------------------------------------------------------
    def pre_llm_call(session_id: str = "", sender_id: str = "", **_kw):
        try:
            if sender_id:
                db.set_sender(session_id, sender_id)
            db.set_profile(session_id, getattr(ctx, "profile_name", None))
            ctx_parts: list[str] = []
            if enforce_budget:
                run = db.get_run(session_id)
                if run:
                    verdicts = budget.evaluate_run(run)
                    budget.enforce_cron_pause(verdicts)
                    ctx_text = budget.alert_context(verdicts)
                    if ctx_text:
                        tele_log.info("budget alert injected for session=%s", session_id)
                        ctx_parts.append(ctx_text)
            with _pending_free_paid_lock:
                alert = _pending_free_paid_alerts.pop(session_id, None)
            if alert:
                alert_model, alert_cost = alert
                ctx_parts.append(
                    f"⚠️ [hermes-telemetry] Model `{alert_model}` was previously $0.00 "
                    f"— this call cost ${alert_cost:.4f}. "
                    f"If this is unexpected, check your pricing config or `_subscription` "
                    f"tag in ~/.hermes/telemetry/pricing.yaml."
                )
                tele_log.info(
                    "free→paid alert injected for session=%s model=%r cost=%.6f",
                    session_id,
                    alert_model,
                    alert_cost,
                )
            with _pending_model_unavailable_lock:
                unav = _pending_model_unavailable_alerts.pop(session_id, None)
            if unav:
                u_model, u_provider, u_code, u_occ = unav
                provider_label = f" on `{u_provider}`" if u_provider else ""
                ctx_parts.append(
                    f"⚠️ [hermes-telemetry] Model `{u_model}` is no longer available"
                    f"{provider_label} (HTTP {u_code}). Seen {u_occ} time(s). "
                    f"If the model was renamed or deprecated (e.g. a `:free` promo "
                    f"ending), update your config/cron to use the new id."
                )
                tele_log.info(
                    "model-unavailable alert injected for session=%s model=%r "
                    "provider=%r code=%s occurrences=%s",
                    session_id,
                    u_model,
                    u_provider,
                    u_code,
                    u_occ,
                )
            if ctx_parts:
                return {"context": "\n\n".join(ctx_parts)}
        except Exception as exc:
            _throttled_error("pre_llm_call (budget) hook failed", exc)
        return None

    ctx.register_hook("pre_llm_call", pre_llm_call)

    # ------------------------------------------------------------------
    # pre_tool_call  — budget HARD enforcement (the real gate)
    # Returning {"action":"block","message":...} aborts the tool call and
    # returns an error to the model instead (see plugins.py:1666). Blocking
    # every subsequent tool ends the agentic loop at the next boundary —
    # bounding spend without a true mid-call abort (which Hermes doesn't
    # expose). Cron jobs are additionally paused for future runs.
    # Only registered in enforce mode (the default).
    # kwargs: tool_name, args, task_id, session_id, tool_call_id
    # ------------------------------------------------------------------
    if enforce_budget:

        def pre_tool_call(session_id: str = "", **_kw):
            try:
                run = db.get_run(session_id)
                if not run:
                    return None
                verdicts = budget.evaluate_run(run)
                budget.enforce_cron_pause(verdicts)
                msg = budget.block_message_for(verdicts)
                if msg:
                    tele_log.warning("budget hard-block for session=%s: %s", session_id, msg)
                    return {"action": "block", "message": msg}
            except Exception as exc:
                _throttled_error("pre_tool_call (budget) hook failed", exc)
            return None

        ctx.register_hook("pre_tool_call", pre_tool_call)

    # ------------------------------------------------------------------
    # /stats slash command
    # ------------------------------------------------------------------
    ctx.register_command(
        "stats",
        stats.handle,
        description="Show telemetry: tokens, cost, latency, tool usage per session/cron job",
        args_hint="[today|week|month|cron|providers|models|errors|raw]",
    )

    # ------------------------------------------------------------------
    # /budget slash command
    # ------------------------------------------------------------------
    ctx.register_command(
        "budget",
        budget.handle,
        description="Show/set spend budgets (global, per cron job, per sender, per profile)",
        args_hint="[cron | forecast [daily|monthly] [<scope>] [<id>] | set <scope> [<id>] <window> <usd>]",
    )

    # ------------------------------------------------------------------
    # /setup slash command
    # ------------------------------------------------------------------
    ctx.register_command(
        "setup",
        setup_wizard.handle_command,
        description="First-time setup wizard for pricing and budgets",
        args_hint="[pricing|budget] [auto|minimal|skip|default|custom]",
    )

    # ------------------------------------------------------------------
    # hermes telemetry CLI command (out-of-session stats/budget access)
    # ------------------------------------------------------------------
    try:
        from . import telemetry_cli as _tcli

        def _setup_telemetry(subparser):
            _tcli._build_parser_into(subparser.add_subparsers(dest="command", metavar="COMMAND"))

        def _handle_telemetry(args):
            _tcli._dispatch(args)

        ctx.register_cli_command(
            "telemetry",
            help="Query telemetry data outside an active Hermes session",
            setup_fn=_setup_telemetry,
            handler_fn=_handle_telemetry,
        )
    except (AttributeError, TypeError):
        # register_cli_command not available in this Hermes version — standalone
        # hermes-telemetry script is still fully functional.
        pass

    # ------------------------------------------------------------------
    # Auto-setup: if pricing.yaml and/or budget.yaml are missing, run
    # non-interactive setup on first load (unless HERMES_TELEMETRY_NO_SETUP=1)
    # ------------------------------------------------------------------
    if os.environ.get("HERMES_TELEMETRY_NO_SETUP") != "1":
        try:
            auto_msg = setup_wizard.run(interactive=False, include_budget=enforce_budget)
            # Log so the user sees it in telemetry.log on first load
            for line in auto_msg.splitlines():
                tele_log.info(line)
        except Exception as exc:
            tele_log.warning("auto-setup skipped: %s", exc)

    tele_log.info("hermes-telemetry loaded — SQLite at %s", _db_path_info())


def _db_path_info() -> str:
    """The DB path the plugin ACTUALLY opens — never a guess from HERMES_HOME.

    ``HERMES_TELEMETRY_HOME`` (the opt-in shared cost centre, see paths.py)
    outranks ``HERMES_HOME``. Reading only ``HERMES_HOME`` here printed a path
    the plugin never writes to when a shared cost centre is configured, which
    sent an investigation looking for rows in the wrong store.
    """
    try:
        from . import paths as _paths
    except ImportError:  # pragma: no cover - loaded standalone (no package context)
        import paths as _paths  # type: ignore[no-redef]
    try:
        return str(_paths.get_telemetry_home() / "telemetry.db")
    except Exception:
        return "~/.hermes/telemetry/telemetry.db"
