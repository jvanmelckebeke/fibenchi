"""Batch indicator computation and sparkline data for group asset pages."""

from collections.abc import Iterable
from datetime import date, timedelta

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import PERIOD_DAYS, WARMUP_DAYS
from app.domain import AssetRef
from app.models import PriceHistory
from app.repositories.asset_repo import AssetRepository
from app.repositories.group_repo import GroupRepository
from app.repositories.price_repo import PriceRepository
from app.schemas.price import IndicatorSnapshotBase
from app.services.compute.indicators import build_indicator_snapshot, compute_indicators
from app.services.compute.utils import prices_to_df
from app.services.fundamentals_cache import merge_fundamentals_from_cache
from app.utils import TTLCache

# In-memory cache for batch indicator snapshots.
# Key: (frozenset of symbols, latest_price_date).
#
# The date in that key only advances when a *newer bar* appears. Every repair
# mechanism in the system fixes a value or backfills an *interior* session —
# a corrected close, a hole filled at 08-12 while 08-13 already exists — and
# none of those move the set-wide max. The key is therefore incapable, in
# principle, of representing the change a heal makes, and the broken snapshot
# would serve out the rest of its TTL. Writers call
# `invalidate_indicator_cache` instead of waiting.
_indicator_cache: TTLCache = TTLCache(default_ttl=600)

# The detail page's rows, keyed (symbol, period, last price date). Held here so
# one invalidation covers both indicator caches.
detail_indicator_cache: TTLCache = TTLCache(default_ttl=300, max_size=200)


def invalidate_indicator_cache(symbols: Iterable[str]) -> int:
    """Drop cached indicators covering any of ``symbols``. Returns entries removed.

    Entries are keyed by the *set* of symbols they were computed for, so one
    repaired symbol invalidates every group snapshot containing it — which is
    the point: those snapshots embed the stale value.
    """
    wanted = {str(s) for s in symbols}
    if not wanted:
        return 0
    detail = detail_indicator_cache.invalidate(lambda key: key[0] in wanted)
    return detail + _indicator_cache.invalidate(lambda key: bool(key[0] & wanted))


async def _get_default_group_refs(db: AsyncSession) -> list[AssetRef]:
    """Get an AssetRef per asset in the default group."""
    group = await GroupRepository(db).get_default()
    if not group:
        return []
    return await AssetRepository(db).list_in_group_refs(group.id)


async def get_batch_sparklines(
    db: AsyncSession,
    period: str = "3mo",
    group_id: int | None = None,
) -> dict[str, list[dict]]:
    """Return close-price sparkline data for assets in a group.

    If group_id is None, uses the default group.
    """
    if group_id is not None:
        refs = await AssetRepository(db).list_in_group_refs(group_id)
    else:
        refs = await _get_default_group_refs(db)
    return await _sparklines_for_refs(db, period, refs)


async def get_sparklines_for_symbols(
    db: AsyncSession,
    symbols: list[str],
    period: str = "3mo",
) -> dict[str, list[dict]]:
    """Close-price sparklines for specific tracked symbols, keyed by symbol.

    The symbol-addressed sibling of the per-group batch, mirroring
    ``compute_indicators_for_symbols``. A roster that spans several groups is
    one call here instead of one per group — and symbols that repeat across
    groups are fetched once, not once per membership. Untracked symbols are
    omitted (no DB price history).
    """
    if not symbols:
        return {}
    refs = await AssetRepository(db).list_refs_by_symbols(symbols)
    return await _sparklines_for_refs(db, period, refs)


async def _sparklines_for_refs(
    db: AsyncSession,
    period: str,
    refs: list[AssetRef],
) -> dict[str, list[dict]]:
    """Close-price series per symbol over the period, in one price query."""
    days = PERIOD_DAYS.get(period, 90)
    start = date.today() - timedelta(days=days)

    if not refs:
        return {}

    by_id = {ref.id: ref for ref in refs if ref.id is not None}

    prices = await PriceRepository(db).list_by_assets_since(list(by_id), start)

    out: dict[str, list[dict]] = {ref.symbol: [] for ref in by_id.values()}
    for p in prices:
        ref = by_id.get(p.asset_id)
        if ref is not None:
            out[ref.symbol].append({"date": p.date.isoformat(), "close": round(p.close, 4)})

    return out


def indicator_history_start() -> date:
    """First date the DB-backed indicator paths load: the 3mo view plus warmup.

    Shared so every consumer of :func:`compute_ref_indicators` starts its EWMAs
    on the same bar, and so reports the same σ-Move for the same stored bar.
    """
    return date.today() - timedelta(days=PERIOD_DAYS["3mo"] + WARMUP_DAYS)


async def load_indicator_history(
    db: AsyncSession,
    refs: list[AssetRef],
) -> dict[AssetRef, list[PriceHistory]]:
    """Stored bars since :func:`indicator_history_start` per ref, in one query.

    Refs without an id or without bars in that window are omitted.
    """
    by_id = {ref.id: ref for ref in refs if ref.id is not None}
    if not by_id:
        return {}
    prices = await PriceRepository(db).list_by_assets_since(list(by_id), indicator_history_start())
    out: dict[AssetRef, list[PriceHistory]] = {}
    for p in prices:
        out.setdefault(by_id[p.asset_id], []).append(p)
    return out


def compute_ref_indicators(ref: AssetRef, prices: list[PriceHistory]) -> pd.DataFrame:
    """The full indicator frame for one asset's stored bars, venue-calendar exact."""
    df = prices_to_df(prices)
    venue = ref.venue
    sessions = venue.session_dates_for_index(df.index) if venue else None
    return compute_indicators(df, session_dates=sessions)


async def _compute_snapshots_for_refs(
    db: AsyncSession,
    refs: list[AssetRef],
) -> dict[str, IndicatorSnapshotBase]:
    """Compute DB-backed indicator snapshots for the refs, with caching.

    The snapshot *values* depend purely on (symbols, latest price date), so the
    cache is keyed by exactly that — identical symbol sets share entries across
    callers (group pages and the symbol-addressed indicators endpoint alike).
    """
    by_id = {ref.id: ref for ref in refs if ref.id is not None}
    if not by_id:
        return {}

    # Build cache key: symbols + latest price date (scope-independent by design)
    latest_date = await PriceRepository(db).get_latest_date(list(by_id))
    cache_key = (frozenset(ref.symbol for ref in by_id.values()), latest_date)

    cached = _indicator_cache.get_value(cache_key)
    if cached is not None:
        return cached

    # Fetch enough history for indicator warmup (SMA50 needs ~50 trading days)
    history = await load_indicator_history(db, list(by_id.values()))

    out: dict[str, IndicatorSnapshotBase] = {}
    for ref in by_id.values():
        prices = history.get(ref, [])
        if len(prices) < 26:  # Need at least MACD slow period
            out[ref.symbol] = IndicatorSnapshotBase(bars=len(prices))
            continue
        out[ref.symbol] = build_indicator_snapshot(compute_ref_indicators(ref, prices))

    # Merge cached fundamental metrics; background-fetch any misses
    merge_fundamentals_from_cache([ref.symbol for ref in by_id.values()], out)

    # The cache hands out these model instances by reference, and the
    # fundamentals merge mutates their ``values`` in place — snapshots must
    # stay mutable (IndicatorSnapshotBase is deliberately not frozen).
    _indicator_cache.set_value(cache_key, out)

    return out


async def compute_and_cache_indicators(
    db: AsyncSession,
    group_id: int | None = None,
) -> dict[str, IndicatorSnapshotBase]:
    """Compute indicator snapshots for assets in a group, with caching.

    If group_id is None, uses the default group.
    """
    if group_id is not None:
        refs = await AssetRepository(db).list_in_group_refs(group_id)
    else:
        refs = await _get_default_group_refs(db)

    return await _compute_snapshots_for_refs(db, refs)


async def compute_indicators_for_symbols(
    db: AsyncSession,
    symbols: list[str],
) -> dict[str, IndicatorSnapshotBase]:
    """Compute indicator snapshots for specific tracked symbols (DB-backed).

    Mirrors the per-group snapshot shape but is addressable by symbol set rather
    than by group — used to fill indicator columns for thesis members that live in
    other groups. Unknown/untracked symbols are omitted (no DB price history).
    """
    if not symbols:
        return {}
    refs = await AssetRepository(db).list_refs_by_symbols(symbols)
    return await _compute_snapshots_for_refs(db, refs)
