# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Companion App

Fibenchi has a **mobile companion app** — a separate repo (`jvanmelckebeke/fibenchi-app`, checked out locally at `../fibenchi-app`). It's a native React Native / Expo (Android-first) app for glanceable market data on the phone. Its own `CLAUDE.md` has the full architecture.

The split of responsibilities, so backend changes don't break it:

- **The app gets live market data and computes indicators itself** — it calls Yahoo Finance directly on-device (native, so not CORS-bound) and ports `movement-stats.ts` / `indicators.py` to TypeScript. Fibenchi does **not** serve live quotes to the app; stored daily closes reach it only through the pulse bundle below.
- **Fibenchi serves the app four bundles:** it tells the app *what to track* (groups / tickers / tags / theses) via `GET /api/companion/config`, and serves the venue trading calendar the app can't compute (no maintained `exchange_calendars` equivalent exists in JS) via `GET /api/companion/calendar`, plus the server-computed portfolio index via `GET /api/companion/portfolio-index` and the pulse via `GET /api/companion/pulse` (recent closes, the last two bars' σ-Move state and the move scale per tracked symbol, built from the same indicator frame as the web's snapshots and cached until a price write, so a cold open skips months of Yahoo bars). Those endpoints are the **only** coupling between the two codebases, and are deliberately separate bundles with independent version constants (`CONFIG_VERSION` / `CALENDAR_VERSION` / `PORTFOLIO_INDEX_VERSION` / `PULSE_VERSION`) — the reason is on `CALENDAR_VERSION` in `schemas/companion.py`.
- **The contract is a single source of truth:** `backend/app/schemas/companion.py` (`CompanionConfig`, `CompanionCalendar`, `CompanionPortfolioIndex`, `CompanionPulse`) is the one definition. `backend/scripts/export_companion_schema.py` emits `backend/companion.schema.json`, `backend/companion.calendar.schema.json`, `backend/companion.portfolio-index.schema.json` and `backend/companion.pulse.schema.json`, which `contract/` packages (with the indicator contract and its golden fixtures) as `@jvanmelckebeke/fibenchi-contract` on npm, the one thing the app installs, so the contract can't drift between Python and TypeScript. A change to any of its artifacts needs a version bump in `contract/package.json`; CI fails the PR without one. `contract/README.md` has the publish flow. Each model carries its own `version: Literal[1]` field the app gates on, bumped independently on any breaking shape change to that bundle (config v1 is intentionally minimal: groups/tickers/tags; pseudo-ETFs/settings would be a later version).

**When touching `app/schemas/companion.py`, `app/services/companion_service.py`, `app/services/companion_calendar_service.py`, `app/services/companion_pulse_service.py`, `app/services/move_scale_service.py`, `app/services/compute/move_scale.py`, `app/routers/companion.py`, or either `companion*.schema.json`: remember the consumer is the separate app.** Re-export the schema after model changes, bump `version` on breaking changes, and keep the contract explicit. (Note: `claudedocs/mobile-companion-pwa-design.md` is an earlier PWA/AWS-proxy design that the native app superseded — it's obsolete.)

## Development Environment

The entire stack runs via Docker Compose:

```bash
docker compose up -d          # Start all services (db, backend, frontend)
docker compose restart backend  # Restart backend after code changes
docker compose logs frontend --tail 20  # Check frontend HMR/build errors
```

| Service  | Internal Port | Exposed Port | Tech                              |
|----------|--------------|--------------|-----------------------------------|
| db       | 5432         | 5432         | PostgreSQL 16                     |
| backend  | 8000         | 18000        | FastAPI + uvicorn (auto-reload)   |
| frontend | 5173         | 5173         | Vite dev server (HMR)             |

The Vite dev server proxies `/api/*` to the backend container.

**Production** uses a separate compose file (`docker-compose.prod.yaml`) and the root `Dockerfile` (multi-stage: Node builds the SPA into `static/`, Python serves it via FastAPI's SPA fallback). Don't run both stacks simultaneously — they share port 18000.

## Commands

**Backend** (run inside container: `docker compose exec backend <cmd>`):
```bash
pytest                            # Run all tests
pytest tests/integration/test_assets.py -k test_name  # Single test
ruff check . && ruff format --check .     # Lint + format check (CI runs both)
ruff format .                     # Fix formatting
```

Without the containers, as in a fresh clone, run the tests from `backend/` with `uv`, which builds the environment itself. Keep `--python 3.12`: these requirements don't run on every newer Python.
```bash
uv run --no-project --python 3.12 --with-requirements requirements-dev.txt python -m pytest
```

**Frontend** (run inside container: `docker compose exec frontend <cmd>`):
```bash
pnpm run lint                     # ESLint, then prettier --check
pnpm run format                   # Fix formatting (prettier --write)
pnpm run build                    # TypeScript check + Vite build
```

Both formatters are enforced: unformatted code fails `pnpm run lint` and the backend's `ruff format --check`, so run `pnpm run format` / `ruff format .` before committing. `.git-blame-ignore-revs` lists the mass-reformat commits; run `git config blame.ignoreRevsFile .git-blame-ignore-revs` once per clone so `git blame` skips them.

**CI** has two halves. PRs on Gitea run `.gitea/workflows/required.yml`, tests only: `ruff check`, `ruff format --check`, the contract-artifact drift check, `pytest` and `pip-audit` (backend), `pnpm lint` + `pnpm build` + `pnpm test` (frontend), the type check of `.orch/iac`, and the `contract/` build and version-bump check. The push mirror triggers `.github/workflows/ci.yaml` on GitHub, which repeats the app and contract checks and publishes `contract/` to npm. A change to one of those checks goes in both files.

**Deploy:** a merge into `dev` runs `.gitea/workflows/iac.yml`, which builds the root `Dockerfile` as `lab/fibenchi` and applies `.orch/iac/` to wstation: `fibenchi` and its Postgres `fibenchi-db`. No image is published for `main`.

## Branching Strategy

Two long-lived branches: `main` and `dev`.

There is one deployed instance and it runs `dev`. Nothing redeploys on a merge to `main`. `main` is the known-good entry point for someone who finds the repo and wants to try it, so a `dev` into `main` PR curates what a newcomer sees. Its quality bar is that a fresh clone comes up from nothing: migrations `0001` to head on an empty database, an accurate README, and a first run with no `.env` and no seeded data. Don't preflight a promotion for deployment risk.

**For larger or risky changes** (schema migrations, multi-file refactors, new features that touch core logic): **always ask the user whether to PR into `dev` instead of `main`**. These changes run on the deployed `dev` instance first, so `main` only gets code that has run there. The flow is: feature branch → PR to `dev` → test on dev environment → PR `dev` into `main`.

**For small, safe changes** (docs, CI tweaks, single-file fixes with passing tests): PR directly to `main` is fine, but `dev` must be kept in sync afterward.

**Sync rules:**
- **Before starting work on `dev`**: always sync dev with main first (`git checkout dev && git merge origin/main`). Dev should never be behind main.
- `dev` updates → `main` only gets updated via PR (never force-push or direct merge)
- After merging a small fix directly to `main`, sync `dev` before any further dev-branch work.

## Architecture

**Backend:** FastAPI (async) → SQLAlchemy async ORM → PostgreSQL via asyncpg. APScheduler runs a daily price sync cron (configurable via `REFRESH_CRON` env var, default `0 23 * * *`).

**Frontend:** React 19 + TypeScript → TanStack React Query for server state → lightweight-charts v5 for charting. Styled with Tailwind CSS + shadcn/ui components. Real-time quotes via SSE (`QuoteStreamProvider` in `main.tsx`).

### Backend Layout

- `models/` — SQLAlchemy declarative models with `Mapped[]` type hints. Asset has a `type` enum (stock/etf/index). Group has an `is_default` bool — exactly one row should carry it (the seeded "Watchlist" group); migration 0014 repairs drift.
- `schemas/` — Pydantic v2 request/response models with `from_attributes` config. All router endpoints use `response_model` for typed OpenAPI schemas.
- `routers/` — FastAPI routers, all prefixed under `/api`. Dependency-injected `AsyncSession` via `get_db()`. Period params use `PeriodType = Literal["1mo","3mo","6mo","1y","2y","5y"]` with `Query()` for automatic 422 validation.
- `services/yahoo/` — Yahoo integration via `yahooquery`; all Yahoo HTTP goes through the one `yahoo_client`. Fetches OHLCV history, validates symbols, detects asset types, fetches ETF holdings.
  - `normalize/` — what we do to a Yahoo frame before it leaves the package: Yahoo's defects, so they live with the provider that has them. `normalize_frame(df, symbol)` is the one entry point and runs a list of pure `(df, symbol) -> df` steps — `UNIVERSAL` for every frame, `BY_KIND` for the ones a single `AssetKind` needs (registry pattern, like `INDICATOR_REGISTRY`). A new quirk is one entry plus a function; never a kind test scattered into the fetch path.
    - `splits.py` — `normalize_splits(df)` rebases pre-split bars onto the current share basis (Yahoo reports a split and declines to apply it, in either direction). Deliberately stateless: it re-decides from the frame's own step across each ex-date every fetch, so it is idempotent and self-corrects when the provider changes its mind. Owns `SPLIT_STEP_FACTOR`, the one definition of "split-sized".
    - `fx_close.py` — `recover_fx_close(df)` rewrites an FX frame's closes as the following bar's open. Yahoo's settled `=X` bar puts the session open in its `close` field, so candles are bodyless and every close-based indicator runs a session stale. Stateless the same way, re-deciding from the frame's own median candle body, so it stops firing if Yahoo starts publishing a real close.
- `services/price_store.py` — `store_frame`, the only way a fetched frame reaches the price table; how it writes and deletes is in `.orch/docs/design/price-store.md`.
- `services/price_sync.py` — Fetches one asset, a range or all assets, and hands the frames to the store.
- `services/price_service.py` — Orchestrates price fetching with `_ensure_warmup_prices` for indicator warmup.
- `services/compute/` — Computational logic, separated from I/O:
  - `indicators.py` — `INDICATOR_REGISTRY` dict mapping indicator IDs to `IndicatorDef` (func, params, output_fields, warmup_periods, snapshot_derived). Computes RSI, SMA, EMA, Bollinger Bands, MACD, ATR, ADX.
  - `group.py` — Batch indicator snapshots with in-memory `TTLCache` (600s). `compute_and_cache_indicators()` caches by `(symbols, latest_date, price revisions)`.
  - `pseudo_etf.py` — Equal-weight performance with quarterly rebalancing. Two modes: `_calc_static` (all constituents from day 1) and `_calc_dynamic` (assets join when price ≥ threshold, prevents penny-stock distortion).
  - `portfolio.py` — Portfolio index using dynamic entry with `min_entry_price=10.0`.
  - `utils.py` — Shared `prices_to_df()` converting ORM objects to indexed DataFrame.
- `domain/` — application-level models that are neither DB rows (`models/`) nor API contracts (`schemas/`); anything may depend on this layer. `domain/session_quote.py`: what a live quote says about a stored bar. `domain/instrument.py`: `classify(ticker) -> Instrument` (`AssetKind` + calendar + currency, decided in one pass — the single place ticker shape is interpreted; downstream asks `ref.kind.is_future` etc., never re-inspects characters; `classify` lazy-imports the listing tables, the one seam keeping domain ↔ market_calendar package inits acyclic). `AssetRef` (`domain/assetref.py`) is *the* asset identity in application code: a `str` subclass (drop-in for plain ticker strings — equality/hash are the ticker's) that knows its instrument traits (`AssetRef("IWDA.AS").venue`, `.currency`, `.calendar_name`, `.kind` — an `AssetKind`: equity/index/crypto/fx/future/unknown) and optionally carries the stored asset `id` (`AssetRef.of(asset)`, built while the ORM row is live). Pipelines and batch loops carry `AssetRef`, never ORM `Asset` rows or loose `(asset_id, symbol)` scalars — ORM instances expire on rollback/commit mid-batch-loop and then raise MissingGreenlet on attribute access.
- `services/market_calendar/` — venue trading-calendar package under `AssetRef`: `listings.py` (pure venue trait data: `SUFFIX_LISTINGS` with calendar+currency per suffix, index table, `EXTENDED_HOURS`), `venue.py`, `schedule.py` (`any_venue_open` gate, `schedule_poll_hint`); public API re-exported from `__init__`. `Venue` (cached per calendar, over `exchange_calendars`) answers session questions for the σ-Move gap guard (`session_dates_for_index` → `compute_indicators(df, session_dates=...)`, so holidays aren't mistaken for feed holes) and schedule questions: `is_open`/`next_open`/`next_close`/`previous_close` and `phase()` (`premarket|open|aftermarket|closed`; extended windows are `EXTENDED_HOURS` data anchored to actual open/close, half-day-aware, US-only). Fail-safe: unknown venue or out-of-range query returns `None` and callers fall back to business-day heuristics; the quote feed's `market_state` remains the live authority.
- `services/entity_lookups.py` — Canonical lookup helpers: `find_asset()` returns `None` (for ephemeral price fetches of untracked symbols like ETF holdings), `get_asset()`/`get_group()`/`get_pseudo_etf()` raise HTTP 404.
- Vocabularies: a closed set the app owns (phases, sessions) is one `StrEnum` in `app/domain/`, never the same strings redefined per module. A set the provider owns (Yahoo `market_state` codes) stays raw strings behind a trait table with a conservative fallback, so a new provider value degrades instead of failing validation.
- Price sources: `services/price_providers/` holds the `PriceProvider` ABC and its Yahoo implementation, and the ABC is the seam for another provider. Fibenchi is a planned consumer of the shared IBKR gateway (`../ibkr-gateway`) and never connects to IB Gateway itself. The gateway's `claudedocs/design.md` says what it will serve fibenchi.
- `utils.py` — `async_threadable` decorator (wraps sync functions for `asyncio.to_thread`), `TTLCache` class.
- `constants.py` — `PERIOD_DAYS` (period string → calendar days), `WARMUP_DAYS` (derived from max indicator warmup periods).

### Frontend Layout

- `lib/api.ts` — Centralized typed API client. All fetch calls go through `request<T>()`. Types mirror backend Pydantic schemas. Content-Type header only set when body is present.
- `lib/queries.ts` — React Query hooks with `keys` factory for cache management. Two stale time tiers: `STALE_5MIN` (most queries) and `STALE_24H` (ETF holdings). `useInvalidatingMutation` helper auto-invalidates query keys on success.
- `lib/quote-stream.tsx` — SSE-backed `QuoteStreamProvider` with exponential backoff reconnection (1s→30s cap). `useQuotes()` returns `Record<string, Quote>`, `useQuoteStatus()` returns connection state (`"connecting" | "connected" | "reconnecting" | "disconnected"`).
- `lib/settings.tsx` — `SettingsProvider` with dual-persistence: loads from `localStorage` synchronously on mount, then async-merges from `/api/settings` (backend wins on conflict). `useSettings()` returns `{ settings, updateSettings }`.
- `lib/indicator-registry.ts` — Central indicator descriptor registry. Three placement types: `"overlay"` (SMA/BB on main chart), `"subchart"` (RSI/MACD below), `"card"` (ATR/ADX as stat cards). Key exports: `getOverlayDescriptors()`, `getSubChartDescriptors()`, `getCardDescriptors()`, `getHoldingSummaryDescriptors()`, `getAllSortableFields()`, `resolveThresholdColor()`, `resolveAdxColor()`, `isPriceDenominated()`.
- `lib/format.ts` — `formatPrice()`, `changeColor()`, `formatChangePct()`, `currencySymbol()`. Also `buildYahooFinanceUrl()` — note: the Yahoo study config strings contain invisible `\u200c` zero-width non-joiner characters that must not be removed.
- `lib/use-price-flash.ts` — `usePriceFlash(price)` hook triggers green/red background flash on price changes, returns `[priceRef, pctRef]`.
- `pages/` — Route pages. Asset detail page conditionally shows ETF holdings for etf-type assets.
- `components/price-chart.tsx` — Main chart component rendering candlestick + overlay series + sub-charts + indicator cards, all inside a `ChartSyncProvider`.
- `components/expanded-asset-chart.tsx` — Shared expanded-row chart used by both `GroupTable` (compact: side-by-side layout) and `HoldingsGrid` (stacked layout with strip charts).
- `components/chart/` — Chart sub-components: Bollinger Band fill primitive, chart legends, pseudo-ETF charts, indicator cards, crosshair sync providers.
- `components/ui/` — shadcn/radix primitives. ESLint `react-refresh/only-export-components` is disabled for this directory since shadcn legitimately exports variant functions.
- `hooks/` — Shared hooks: `useChartLifecycle` (ResizeObserver + theme + cleanup), `useDebouncedValue`, `useTrackedSymbols`.

### Provider Hierarchy

The provider nesting order in `main.tsx` matters:

```
QueryClientProvider (staleTime=30s, retry=1)
  └─ SettingsProvider        ← loads from localStorage, then merges from backend
      └─ QuoteStreamProvider ← SSE stream with reconnection
          └─ BrowserRouter
              └─ App
```

### Chart System

The charting layer has four architectural tiers:

1. **`chart-builders.ts`** — Pure factory functions (no React). `createMainChart()`, `createOverlays()`, `createSubChart()`, `setMainSeriesData()`, `setAllOverlayData()`, `setSubChartData()`, `addAnnotationMarkers()`. These read from the indicator registry to construct charts.

2. **`chart-utils.ts`** — Theming: `baseChartOptions(container, height)`, `useChartTheme()` (reactive, watches `MutationObserver` on `<html>` class), `getChartTheme()` (imperative snapshot). `STACK_COLORS` — 10-color palette for pseudo-ETF breakdown charts.

3. **`ChartSyncProvider`** — Per-asset sync group. Charts self-register via `useRegisterChart()`. Syncs visible time range and crosshair position across all registered charts. Exposes `useChartHoverValues()` (for legends), `useChartLatest()` (the quote and the last row's snapshot) and `useChartData()` (prices + indicators).

4. **`CrosshairTimeSyncProvider`** — Opt-in pub/sub layer for synchronizing crosshair time across *multiple independent* `ChartSyncProvider` instances (e.g., expanded rows in pseudo-ETF holdings). Uses refs (not state) to avoid re-renders on every crosshair move.

### Backend Startup Sequence

On startup (`main.py` lifespan):
1. `load_currency_cache(db)` — populates in-memory currency lookup to avoid per-request DB hits
2. APScheduler schedules everything in `app/background_tasks/` — jobs live in `jobs.py` and self-register via the `@background_task(id=..., trigger=...)` decorator (registry pattern, like `INDICATOR_REGISTRY`); adding a job never touches `main.py`. A trigger may be a factory returning `None` to disable just that job (e.g. malformed `REFRESH_CRON` disables `price_refresh` with a warning; everything else still runs). Placement rule: code reachable *only* from the scheduler lives in this package (e.g. `price_heal.py` and `split_heal.py`, the heal-job logic) — `services/` is for logic that requests or multiple entry points share. Pure vocabulary/trait tables with no I/O (e.g. `market_state.py`) live in `app/domain/`.
3. `scheduled_refresh()` job: `sync_all_prices` → `compute_and_cache_indicators` (pre-warms cache so first group page load is instant) → `warm_pulse_cache` (same for the companion pulse and the move scales it carries, which the board reads from `GET /api/move-scales`; startup warms it too)

## Key Patterns

- **Default-group soft delete:** The `Watchlist` group (flagged `is_default=true`, seeded by migration 0004) acts as the default container. `DELETE /api/assets/{symbol}` removes the asset from this default group only — the row and any other group memberships are preserved (so pseudo-ETF constituent relationships remain intact). If no default group exists, the endpoint raises HTTP 500; migration 0014 self-heals drifted instances.
- **Pseudo-ETFs:** User-created baskets with equal-weight allocation, quarterly rebalancing (months 1,4,7,10), separate thesis/annotations tables.
- **Generic components:** `ThesisEditor` and `AnnotationsList` accept data + callbacks as props, reused across asset detail and pseudo-ETF detail pages.
- **Price warmup:** Indicator endpoint fetches `WARMUP_DAYS` extra calendar days before the display period to warm up SMA50/Bollinger Bands. Derived from `max_warmup_periods * 2.3`.
- **SSE quote stream:** Backend pushes quotes for assets in any group via SSE (`AssetRepository.list_in_any_group_refs`) with adaptive intervals (15s during market hours, 60s pre/post, 300s closed). Frontend reconnects with exponential backoff (1s→30s) on disconnect.
- **Stale price animation:** Group table falls back to DB-cached indicator prices when no live SSE quote is available. During market hours, stale values show a pulsing opacity animation (`.stale-price` CSS class). Suppressed when `market_state` is `CLOSED` or `POSTPOST` (post-market ended).
- **Price flash:** `usePriceFlash` hook triggers green/red background fade animation (1.8s) on price tick changes, using a reflow trick to restart CSS animations on repeated same-direction ticks.
- **SPA fallback:** In production, the root `Dockerfile` copies the built SPA into `static/`. `main.py` mounts it and serves `index.html` for all non-API, non-asset routes. In dev, this directory doesn't exist so the mount is skipped.

## Comments

Most files carry few comments, and that is the norm. Two things earn a long
one:

**A measurement.** A constant picked by sweeping the real book keeps the
numbers that picked it. `SPLIT_STEP_FACTOR` names the genuine 0.75 sessions it
has to clear; without them the next reader rounds it to something tidier and
the split heal quietly stops examining 3:2 splits.

**A rejected design.** Say why the obvious alternative fails, once, where
someone would reach for it. `normalize/splits.py` explains why there is no applied-splits
table — that paragraph is the reason nobody has added one.

Nothing else does. No issue or PR refs (`#658`) in comments, and no comment that tells the story of the bug behind the code. State what holds now and why the obvious alternative is wrong. Some older comments break this; match the rule, and don't retrofit them unasked. In particular: don't restate the mechanism beside the
mechanism, and don't state one idea in the module docstring, again above the
constant, and a third time in the function that uses it. Pick the single place
a reader arrives from.

Code that infers something from ambiguous provider data runs heavier, because
a wrong inference there is silent and permanent. That is a ceiling for those
files, not a target for new code.

## Testing

Backend tests use **SQLite in-memory** (`sqlite+aiosqlite:///:memory:`) — no database service needed. The `conftest.py` overrides `get_db()` with a test session. Note: SQLite runs a `pg_insert` upsert when `on_conflict_do_update` names its key columns with `index_elements`, so price tests write for real. Don't mock the upsert.

Tests seed ~500 days of price data to avoid triggering Yahoo Finance sync (the backend auto-fetches if stored data is insufficient).

All test files use `pytestmark = pytest.mark.asyncio(loop_scope="function")` for async test discovery.

`test_holdings` makes real network calls to Yahoo Finance and may fail with DNS errors in isolated environments — this is a known limitation.

## Database

PostgreSQL with async SQLAlchemy. Schema is managed via **Alembic** migrations (`backend/alembic/`). `alembic upgrade head` runs automatically on container startup (before uvicorn). The initial migration (`0001`) is idempotent — it detects existing tables and skips creation, so it works for both fresh and pre-existing databases.

To create a new migration after model changes:
```bash
docker compose exec backend alembic revision --autogenerate -m "description"
```

DB credentials: `fibenchi/fibenchi@db:5432/fibenchi` (dev only).
