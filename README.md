<p align="center">
  <img src="docs/brand/banner.svg" width="100%" alt="hermes-telemetry: observability + budget guardrails for Hermes Agent">
</p>

> *Observability + budget guardrails for [Hermes Agent](https://github.com/NousResearch/hermes-agent)*

**Budget enforcement + observability for Hermes Agent. A plugin that can stop a run from doing more work once it is over budget, not just report it afterwards.**

A comprehensive telemetry plugin that captures real usage data, enforces budget limits, and provides detailed cost analysis for AI agent operations. Built for the [Hermes Agent Challenge](https://dev.to/devteam/join-the-hermes-agent-challenge-1000-in-prizes-13cd) by [Nadia Ujovich](https://nadiaujovich.dev).

**The differentiator: it can _stop_ further work once a budget is breached — not just report it after the fact.** Set a daily cap below current spend, and the next cron run's tool calls are blocked by the budget:

![Budget enforcement demo: a $0.001 daily global cap is set, current spend already exceeds it, and the next marketing cron run is blocked by the resulting hard breach](docs/budget_enforcement.gif)

*`/budget set global daily 0.001` writes the cap to `budget.yaml`; current spend ($0.0102) already exceeds it, so `/budget` re-renders at 1020% `[daily]` — a hard breach — and the next marketing cron run is blocked by the budget.*

[![Hermes Agent](https://raw.githubusercontent.com/NousResearch/hermes-agent/HEAD/assets/banner.png)](https://raw.githubusercontent.com/NousResearch/hermes-agent/HEAD/assets/banner.png)

[![License: MIT](https://img.shields.io/badge/License-MIT-blue.svg)](https://camo.githubusercontent.com/08cef40a9105b6526ca22088bc514fbfdbc9aac1ddbf8d4e6c750e3a88a44dca/68747470733a2f2f696d672e736869656c64732e696f2f62616467652f4c6963656e73652d4d49542d626c75652e737667) [![Tests: 943 passing](https://img.shields.io/badge/Tests-943%20passing-green.svg)](https://img.shields.io/badge/Tests-943%20passing-green.svg) [![Provider Support](https://img.shields.io/badge/Providers-OpenRouter-orange.svg)](https://img.shields.io/badge/Providers-OpenRouter-orange.svg) [![Challenge Entry](https://img.shields.io/badge/Hermes%20Agent-Challenge%20Entry-purple.svg)](https://camo.githubusercontent.com/d0c993fdf35127e435629279025d4b1892e351f5e04ce1547329686aa4223366/68747470733a2f2f696d672e736869656c64732e696f2f62616467652f4865726d65732532304167656e744d4368616c6c656e6765253230456e7472792d707572706c652e737667)

-----

Hermes Agent runs autonomously — across sessions, platforms, and cron jobs — which
means it can keep spending even when you're not watching.
**hermes-telemetry lives inside the runtime**, records every API and tool call, and
enforces budget limits at the tool-call gate: once a hard limit is breached, every
further tool call is blocked, and a breached cron-job budget also pauses that job. Hermes cannot abort a
model call that is already in flight, so that response still completes and is billed —
see [Budgets](https://nujovich.github.io/hermes-telemetry/guides/budgets/) for exactly
what enforcement can and cannot stop.

> This plugin targets a gap raised repeatedly in the Hermes tracker: **budget
> enforcement for unattended runs** — blocking further work once spend passes a cap,
> not just reporting it after the fact (see [#23419](https://github.com/NousResearch/hermes-agent/issues/23419)
> and [#26382](https://github.com/NousResearch/hermes-agent/issues/26382)). It
> complements — it does not replace — the first-class telemetry work in
> [#51714](https://github.com/NousResearch/hermes-agent/pull/51714).

```
Your Hermes session
  ↓ every API call and tool call
hermes-telemetry (runtime-integrated plugin)
  → records tokens, cost, latency, and tool calls
  → injects a one-time notice at the soft budget limit
  → blocks every further tool call at the hard limit
  → logs to SQLite with WAL mode
  → syncs OpenRouter pricing automatically
  ↓
LLM provider and tools
```

> **Not a log reader.** TokenTelemetry and similar tools read what already happened.
> hermes-telemetry hooks into the Hermes runtime and can *stop* what happens next.

**Design principle:** observability is invisible to the model. Everything goes through hooks. The only user-facing surfaces are `/stats`, `/budget`, and `/setup`.

-----

## Documentation

> ### 📖 Full documentation: **<https://nujovich.github.io/hermes-telemetry/>**

| Topic | Page |
|-------|------|
| What it measures | [Introduction](https://nujovich.github.io/hermes-telemetry/getting-started/introduction/) |
| Install, enable, update | [Installation](https://nujovich.github.io/hermes-telemetry/getting-started/installation/) |
| First data in minutes | [Quick start](https://nujovich.github.io/hermes-telemetry/getting-started/quick-start/) |
| First-load defaults and `/setup` | [Setup wizard](https://nujovich.github.io/hermes-telemetry/getting-started/setup-wizard/) |
| `/stats` and `/budget` in chat | [Slash commands](https://nujovich.github.io/hermes-telemetry/guides/slash-commands/) |
| Terminal usage, date filters, JSON | [Standalone CLI](https://nujovich.github.io/hermes-telemetry/guides/standalone-cli/) |
| Both web dashboards, remote access | [Dashboard](https://nujovich.github.io/hermes-telemetry/guides/dashboard/) |
| `budget.yaml`, soft and hard enforcement | [Budgets](https://nujovich.github.io/hermes-telemetry/guides/budgets/) |
| `pricing.yaml`, auto-refresh, snapshots | [Pricing](https://nujovich.github.io/hermes-telemetry/guides/pricing/) |
| Shared telemetry home, `sync-profiles` | [Profiles and shared home](https://nujovich.github.io/hermes-telemetry/guides/profiles/) |
| Verify your provider reports usage | [Provider probe](https://nujovich.github.io/hermes-telemetry/guides/provider-probe/) |
| Files, environment variables | [Configuration](https://nujovich.github.io/hermes-telemetry/reference/configuration/) |
| What it cannot do | [Known limitations](https://nujovich.github.io/hermes-telemetry/reference/known-limitations/) |
| Common problems | [Troubleshooting](https://nujovich.github.io/hermes-telemetry/reference/troubleshooting/) |
| Recorded end-to-end validation | [Proof of concept](https://nujovich.github.io/hermes-telemetry/reference/proof-of-concept/) |
| Hooks, database schema, concurrency | [Internals](https://nujovich.github.io/hermes-telemetry/internals/) ([Hook pipeline](https://nujovich.github.io/hermes-telemetry/internals/hook-pipeline/), [Database layer](https://nujovich.github.io/hermes-telemetry/internals/database-layer/)) |
| Release history | [Changelog](https://nujovich.github.io/hermes-telemetry/reference/changelog/) |

-----

## Table of Contents

- [Documentation](#documentation)
- [Installation](#installation)
- [Quick Start](#quick-start)
- [Data Access and Privacy](#data-access-and-privacy)
- [Running Tests](#running-tests)
- [Comparison](#comparison)
- [License](#license)
- [Hermes Agent Challenge](#hermes-agent-challenge)

-----

## Installation

Hermes plugins are **opt-in** — you must both install and enable the plugin.

```
hermes plugins install nujovich/hermes-telemetry
hermes plugins enable hermes-telemetry
hermes gateway restart
```

Prefer a manual install? `git clone https://github.com/nujovich/hermes-telemetry ~/.hermes/plugins/hermes-telemetry`
and enable it the same way. Plugin changes only take effect after a gateway restart. The
[Installation guide](https://nujovich.github.io/hermes-telemetry/getting-started/installation/)
covers the command-line tool, the dashboard plugin, and updating.

-----

## Quick Start

1. Install and enable the plugin, then restart the gateway
1. Run any session, then type `/stats` to see captured data
1. Optionally review `pricing.yaml` and `budget.yaml`, which the setup wizard generates on first load

That's it. The plugin captures data automatically — no agent action required. Cost is
always an estimate computed from a local pricing table; see
[What it measures](https://nujovich.github.io/hermes-telemetry/getting-started/introduction/#what-it-measures).

-----

## Data Access and Privacy

What the plugin stores, reads and contacts, so you can decide before installing. It has no
usage reporting: it sends nothing to the author or to any analytics service. Budget and
model notices (amounts spent, limits, model names) are added to the conversation, so
your model provider sees those.

**What it stores.** Tokens, cost, latency, model, provider and tool names, with the session,
sender, profile and cron job they belong to, in `~/.hermes/telemetry/`. It never stores
prompts, replies, tool arguments or tool results. Failed API calls keep the provider's error
message, cut to 500 characters. The log of failed calls is pruned after 30 days
([configurable](https://nujovich.github.io/hermes-telemetry/reference/configuration/#environment-variables));
the rest stays until you delete it.

**What it reads from Hermes, outside its own files:**

|Data                                                       |Read by                               |Why                               |
|-----------------------------------------------------------|--------------------------------------|----------------------------------|
|Session ids, from the `state.db` of every profile home     |Standalone dashboard                  |Hide sessions you deleted         |
|Number of messages per period, from the running profile's `state.db`|Standalone dashboard         |Activity chart. The message text is never displayed or copied|
|Cron job list (`cron/jobs.json`) and the file names in `cron/output/`|Standalone dashboard        |Name the jobs and date their runs. The output files are not opened|
|Mixture-of-Agents presets, from the Hermes config          |Plugin, when a session uses a preset  |Record which models ran           |
|Each profile's `.env` and `config.yaml`                    |`hermes-telemetry sync-profiles` only |Find the shared telemetry home and check the plugin is enabled|

The dashboard opens `state.db` read-only.

**What it blocks or changes in Hermes:**

- On first load it creates a budget of $5 a day and $100 a month. Once you go over it, every
  tool call is blocked until the day or month ends. You can change the limits, or
  [turn blocking off](https://nujovich.github.io/hermes-telemetry/getting-started/setup-wizard/#enforcement-mode)
  with `observe` mode.
- When a cron job goes over its own budget, the plugin also pauses that job. This does not
  happen in `observe` mode either.
- `hermes-telemetry sync-profiles --apply` sets `HERMES_TELEMETRY_HOME` in each profile's
  `.env`. It runs only when you call it, and without `--apply` it only shows the changes.

**What it contacts:**

- `openrouter.ai/api/v1/models`, the public price list: on first load and then at most once a day.
- Hermes's own price lookup for the models you use. Depending on the model, Hermes may ask
  OpenRouter, models.dev or your provider's `/models` endpoint.
- `cdn.jsdelivr.net`, for Chart.js: only from the standalone dashboard page, and only if its
  local copy fails to load.

The standalone dashboard runs only when you start it. It has no login, so it listens on
`127.0.0.1` unless you pass `--host`. The plugin runs no shell commands; its only background
work is a thread that watches `budget.yaml` for changes.

-----

## Comparison

|                  |hermes-telemetry|TokenTelemetry       |Martin Loop         |
|------------------|----------------|---------------------|--------------------|
|Hermes-native     |✅ Native plugin |❌ Reads external logs|❌ No Hermes support |
|Budget enforcement|✅ Blocks further tool calls|❌ Observe only       |✅ But not for Hermes|
|Real-time         |✅ Pre-tool-call |❌ Post-hoc           |✅ Pre-attempt       |
|Requires Hermes   |✅ Hermes only   |Any agent            |Claude Code / Codex |
|Local dashboard   |✅               |✅ (more complete)    |❌                   |
|Open source       |✅ MIT           |✅ MIT                |✅ MIT               |

**When to use TokenTelemetry instead:** if you need a multi-agent dashboard (Claude Code + Codex + Hermes in one place), TokenTelemetry is the right choice. hermes-telemetry is purpose-built for Hermes operators who need budget enforcement, not just visibility.

-----

## Running Tests

```
cd hermes-telemetry
pip install pytest pyyaml
pytest tests/ -v
```

**Test suite (943 tests, 943 passing):**

|File                             |Tests|Coverage                                                                                                                       |
|---------------------------------|-----|-------------------------------------------------------------------------------------------------------------------------------|
|`test_db.py`                     |146  |Schema migrations (v1→v20, incl. the #89 known-free repair), CRUD, aggregations, concurrent WAL writes, `known_free_models`, pricing snapshots, subagent edges, turn identity + the failure ledger, ledger retention (v19 `ts` index, age prune, env policy), schema-version markers (v19 + v20), cache layer|
|`test_pricing.py`                |107  |Cache/reasoning split, no double-counting of `prompt_tokens`, YAML overrides, prefix matching, provider-aware source guard, NIM seeds (incl. `nemotron-3-ultra` paid + `:free` suffix → $0 rule), subscription tag, unknown model handling, `is_explicitly_priced`, `get_known_free_models`, `snapshot_to_price`/`core_price` priority (core-pricing-primary)|
|`test_dashboard.py`              |69   |HTML dashboard rendering, auto-refresh, chart data endpoints, viewer-timezone budget windows, cache layer (TTL / serve-stale), #128 shared-home visibility filter (`state.db` across profile homes, single-parameter `json_each` binding), read-only `state.db` access  |
|`test_telemetry_cli.py`          |55   |CLI subcommands (stats incl. `errors`/budget/pricing/sync-profiles), all window variants, text + `--json` output, entry point smoke test, tracked exec bit on the standalone binary and the pre-commit hook, date-range label edge cases|
|`test_budget.py`                 |47   |ok/soft/hard verdicts, estimated-to-soft degradation, anti-spam ledger, cron pause, per-scope routing, `/budget set` (default + per-profile/id override) hot-reload|
|`test_dashboard_plugin_api.py`   |35   |Plugin dashboard API: per-profile scoping clauses, efficiency/smells/budget endpoints                                          |
|`test_pricing_drift.py`          |33   |Drift vs core snapshots: threshold, subscription skip, canonical collapse, provider-assumed routing, `--apply` write-back, multi-provider recency, malformed-YAML safety, CLI|
|`test_sync_profiles.py`          |31   |Profile consolidation via `HERMES_TELEMETRY_HOME`: `.env` upsert, name scoping, template preservation, per-state repair hints (install vs enable)                       |
|`test_stats_smells.py`           |22   |Anti-pattern (smell) detection and scoring                                                                                     |
|`test_shared_home_profile_attribution.py`|12|Shared-home DB path reporting + per-row profile attribution: v20 migration, backfill, `profile=` on `record_tool_call` / `record_llm_call`, NULL default|
|`test_packaging.py`              |4    |Packaging contract: pyyaml declared in `[project].dependencies`, every runtime dependency upper-bounded, setuptools maps the repo root to `hermes_telemetry`, wizard module is not named `setup.py`|
|`test_dashboard_html_escaping.py`|1   |Standalone dashboard never interpolates `err.message` into HTML unescaped                                                        |
|`test_setup.py`                  |23   |First-time setup wizard, pricing/budget file generation, interactive + non-interactive paths                                   |
|`test_pricing_snapshots.py`      |24   |Core-sourced pricing snapshots: append-per-change, `resolved_model` canonicalization, capture throttle, incomplete-snapshot fallback|
|`test_observation_mode.py`       |10   |Enforce-default mode, upgrade path (no get_config still blocks), observe opt-in, watcher always on, /budget not-enforced notice, mode normalisation (case/whitespace, non-string → enforce)|
|`test_init.py`                   |70   |Cron session ID regex, tool success/failure parsing, free→paid transition alert (detection, queueing, injection, backfill), v18 hook wiring (turn identity + failure ledger), ledger retention wiring (load-time + throttled prune, short busy timeout, 1h retry after a skip, never on `pre_tool_call`), hot-path error-log throttling |
|`test_stats_errors.py`           |23   |Failed-attempt error rate on the `/stats` summary (omitted at zero), `/stats errors` view, period/date-range/`--profile` filtering                |
|`test_stats_models.py`           |19   |Per-model breakdown, `/stats models` output format                                                                             |
|`test_subagent_reconciliation.py`|15   |Parent + child hook sequence, token reconciliation, no double-counting                                                         |
|`test_pricing_refresh.py`        |23   |Auto-refresh from OpenRouter API, change detection, manual override preservation, subscription-model metadata, `HERMES_TELEMETRY_HOME` resolution|
|`test_stats_providers.py`        |15   |Real vs estimated per provider, `/stats providers` output format, Nous warning dedup                                           |
|`test_stats_efficiency.py`       |12   |Per-session efficiency scoring (0–100)                                                                                         |
|`test_moa.py`                    |11   |Mixture-of-Agents (MoA) telemetry capture                                                                                      |
|`test_sync_profiles_cli.py`      |7    |`sync-profiles` CLI wiring, dry-run + `--apply`                                                                                |
|`test_pricing_backfill.py`       |7    |Seed pricing snapshots for historical models (coverage seed, fail-open, idempotent)                                            |
|`test_pricing_recalculate.py`    |9    |Historical cost recalc vs current `pricing.yaml`: explicit-row filter (estimated/assumed excluded), dry-run vs `--apply`, run rollup refresh, unpriced-model skip, CLI|
|`test_telemetry_home_sites.py`   |7    |Every telemetry-file site (stats pricing footer, dashboard budget path, `telemetry.log`, startup DB-path line, pricing sentinel) honors `HERMES_TELEMETRY_HOME` (#159)|
|`test_api_duration_guard.py`     |14   |Unreadable or out-of-range (negative, >24h, 1e16) `api_duration` keeps the `llm_calls` row with cost intact and `latency_ms` NULL (#160)|
|`test_paths.py`                  |6    |Telemetry path resolution precedence: `HERMES_TELEMETRY_HOME` > `HERMES_HOME` > `~/.hermes`                                     |
|`test_dashboard_plugin_isolation.py`|6 |Enforces zero shared Python code between the two dashboard surfaces                                                             |
|`test_isolation.py`              |5    |`HERMES_HOME` redirect, no writes to real `~/.hermes`                                                                          |
|`test_pricing_hot_reload.py`     |3    |In-process cache invalidation on pricing update                                                                                |
|`test_moa_integration.py`        |3    |MoA end-to-end integration                                                                                                     |
|`test_budget_per_profile.py`     |3    |Per-profile budget scoping                                                                                                     |
|`test_profile_capture.py`        |2    |Per-profile attribution capture                                                                                                |
|`test_logging_isolation.py`      |2    |Plugin logger state isolation between tests                                                                                    |
|`test_ci_config.py`              |5    |CI runs on `pull_request` (GitHub blocks `pull_request_target` on public repos). Lint toolchain pin: `.ruff-version` is the single source of truth, CI installs from it, the pre-commit hook warns on version skew, `*.md` excluded from formatting|
|`test_budget_atomic.py`          |18   |Atomic `budget.yaml` writes: unique temp file + fsync + `os.replace`, existing mode kept, symlink target followed, temp cleanup on failure, concurrent writers never share a temp file, and the shared `pricing_refresh` primitive that `budget.py` and the setup wizard both use|
|`test_stats_profile_filter.py`  |14   |`/stats --profile` on summary/providers/models: session_id subquery join, `-` NULL-profile bucket, slash flag parsing, CLI text + JSON wiring|
|`test_stats_profile_filter_eff_smells.py`|9 |`--profile` on the efficiency and smells slash views, incl. the `-` bucket|
|`test_stats_profile_filter_cron_raw.py`|16 |`--profile` on cron and raw views (slash + CLI), `cost_by_job` / `recent_runs` / `unattributed_child_cost` filtering, empty-result labels, unfiltered default unchanged|

Counts above are per-file collected totals, measured on this branch with `pytest tests/ -q` and the optional `fastapi` test dependency installed (943 collected; a py3.8 shell shows 935 passed + 8 skipped — the six zoneinfo-guarded tests and the two `Connection.setlimit` tests, which need Python 3.11+). CI installs only `pytest` + `pyyaml`, so `test_dashboard_plugin_api.py` and two tests in `test_telemetry_home_sites.py` skip there and the same command reports **906 passed, 37 skipped** on Python 3.11+.

No live Hermes is required — all tests are self-contained with in-memory SQLite.

-----

## License

MIT — see [LICENSE](https://github.com/nujovich/hermes-telemetry/blob/main/LICENSE).

-----

## Hermes Agent Challenge

This plugin was built for the [**Hermes Agent Challenge**](https://dev.to/devteam/join-the-hermes-agent-challenge-1000-in-prizes-13cd) — a $1,000 competition to build the most useful Hermes Agent plugins and extensions.

**🔗 Challenge Entry:** [hermes-telemetry on dev.to](https://dev.to/devteam/join-the-hermes-agent-challenge-1000-in-prizes-13cd)

**🛠️ Built by:** [Nadia Ujovich](https://github.com/nujovich)

**💡 Why this plugin:** Every AI system needs observability and cost control. This plugin gives Hermes Agent users the visibility to optimize their workflows and the guardrails to prevent bill shock — essential for production deployments and automated cron jobs.

-----

*Made with ☕ for the Hermes Agent ecosystem*
