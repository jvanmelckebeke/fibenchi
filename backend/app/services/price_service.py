"""Price and indicator business logic — ensures data, caching, ephemeral fetch."""

import logging
from datetime import date, datetime, timedelta

import pandas as pd
from fastapi import HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from app.constants import PERIOD_DAYS, WARMUP_DAYS
from app.domain import FIRST_SESSION_UNSETTLED, AssetRef
from app.models import Asset, PriceHistory
from app.repositories.price_repo import PriceRepository, price_revisions
from app.schemas.price import AssetDetailResponse, IndicatorResponse, PriceResponse
from app.services.compute.indicators import INDICATOR_REGISTRY, compute_indicators, safe_round
from app.services.compute.utils import prices_to_df
from app.services.fundamentals_cache import merge_fundamentals_into_rows
from app.services.price_providers import get_price_provider
from app.services.price_sync import sync_asset_prices, sync_asset_prices_range, sync_unstored_asset_prices
from app.utils import TTLCache

logger = logging.getLogger(__name__)

# In-memory indicator cache: keyed (symbol, period, last price date, price revision)
_indicator_cache: TTLCache = TTLCache(default_ttl=300, max_size=200)

# Cache of earliest known price dates per asset.  Keyed by asset_id, stores the
# earliest date available after a backfill attempt was made.  When a requested
# period starts before this date we know Yahoo has no data for the gap, so we
# skip the fetch.  TTL of 24h means at most one redundant Yahoo call per day per
# asset after a restart — acceptable since the daily cron updates prices anyway.
_earliest_date_cache: TTLCache = TTLCache(default_ttl=86400, max_size=500)


def _display_start(period: str) -> date:
    """Return the earliest date to include in the response for a given period."""
    days = PERIOD_DAYS.get(period, 90)
    return date.today() - timedelta(days=days)


def _backfill_already_attempted(asset_id: int, requested_start: date) -> bool:
    """Check if we already know that no data exists before the cached earliest date.

    Returns True if we previously attempted a backfill for this asset and the
    earliest available date in the DB is still after ``requested_start``.  This
    means Yahoo has no data for the gap, so fetching again would be a no-op.
    """
    cached_earliest = _earliest_date_cache.get_value(asset_id)
    if cached_earliest is None:
        return False
    # If the requested start is before (or equal to) what we already know is
    # the earliest available date, skip the fetch — there's nothing to get.
    return requested_start <= cached_earliest


async def _fetch_ephemeral(symbol: str, period: str, warmup: bool = False) -> pd.DataFrame:
    """Fetch price data from Yahoo without persisting to DB."""
    days = PERIOD_DAYS.get(period, 90)
    if warmup:
        days += WARMUP_DAYS
    start_date = date.today() - timedelta(days=days)
    try:
        provider = get_price_provider()
        df = await provider.fetch_history(symbol.upper(), start=start_date, last=date.today())
    except (ValueError, KeyError):
        raise HTTPException(404, f"No price data available for {symbol}")

    if df.empty:
        raise HTTPException(404, f"No price data available for {symbol}")

    # Normalise index to plain date objects — Yahoo (and mocked providers)
    # may return DatetimeIndex or mixed date/datetime indexes.
    if isinstance(df.index, pd.DatetimeIndex):
        df.index = pd.Index(df.index.date, name=df.index.name)
    elif df.index.dtype == object and len(df) and isinstance(df.index[-1], datetime):
        df.index = pd.Index(
            [d.date() if isinstance(d, datetime) else d for d in df.index],
            name=df.index.name,
        )

    return df


async def _backfill(db: AsyncSession, asset: Asset, prices: list[PriceHistory], start: date) -> list[PriceHistory]:
    """Sync from ``start`` to today and return the stored prices.

    A provider without data leaves ``prices`` to be served as they are.
    """
    earliest_before = prices[0].date
    try:
        await sync_asset_prices_range(db, AssetRef.of(asset), start, date.today())
    except ValueError:
        # Not cached: the provider raises the same for an outage.
        logger.warning("Backfill for %s failed; serving stored prices", asset.symbol, exc_info=True)
        return prices
    prices = await PriceRepository(db).list_by_asset(asset.id)
    # If the earliest date didn't move, Yahoo has no data for the gap.
    # Cache this so future requests skip the fetch.
    if prices and prices[0].date >= earliest_before:
        _earliest_date_cache.set_value(asset.id, prices[0].date)
    return prices


async def _ensure_prices(db: AsyncSession, asset: Asset, period: str) -> list[PriceHistory]:
    """Load all prices from DB, fetching from Yahoo if the requested period isn't covered."""
    price_repo = PriceRepository(db)
    prices = await price_repo.list_by_asset(asset.id)

    needed_start = _display_start(period)

    if not prices:
        count = await sync_unstored_asset_prices(db, AssetRef.of(asset), period)
        if count is None:
            raise HTTPException(404, FIRST_SESSION_UNSETTLED)
        if count == 0:
            raise HTTPException(404, f"No price data available for {asset.symbol}")
        prices = await price_repo.list_by_asset(asset.id)
        if not prices:
            raise HTTPException(404, f"No price data available for {asset.symbol}")
    elif prices[0].date > needed_start:
        if not _backfill_already_attempted(asset.id, needed_start):
            prices = await _backfill(db, asset, prices, needed_start)

    return prices


async def _ensure_warmup_prices(
    db: AsyncSession,
    asset: Asset,
    prices: list[PriceHistory],
    start: date,
) -> list[PriceHistory]:
    """Backfill warmup-period prices if the stored history doesn't reach far enough back.

    Checks whether the earliest stored price is after the warmup start date.
    If so, attempts to sync the missing range from Yahoo.  Returns the
    (possibly updated) price list.
    """
    warmup_start = start - timedelta(days=WARMUP_DAYS)

    if prices and prices[0].date > warmup_start:
        if not _backfill_already_attempted(asset.id, warmup_start):
            prices = await _backfill(db, asset, prices, warmup_start)

    return prices


def _df_to_price_rows(df: pd.DataFrame, start: date) -> list[PriceResponse]:
    ohlc_cols = ["open", "high", "low", "close"]
    rows = []
    for dt, row in df.iterrows():
        if dt < start or row[ohlc_cols].isna().any():
            continue
        rows.append(
            PriceResponse(
                date=dt,
                open=round(float(row["open"]), 4),
                high=round(float(row["high"]), 4),
                low=round(float(row["low"]), 4),
                close=round(float(row["close"]), 4),
                volume=int(row["volume"]),
            )
        )
    return rows


def _df_to_indicator_rows(indicators: pd.DataFrame, start: date) -> list[IndicatorResponse]:
    rows = []
    for dt, row in indicators.iterrows():
        if dt < start:
            continue
        values: dict[str, float | None] = {}
        for defn in INDICATOR_REGISTRY.values():
            for col in defn.output_fields:
                decimals = defn.field_decimals.get(col, defn.decimals)
                values[col] = safe_round(row[col], decimals)
        rows.append(
            IndicatorResponse(
                date=dt,
                close=round(row["close"], 4),
                values=values,
            )
        )
    return rows


async def get_prices(db: AsyncSession, asset: Asset | None, symbol: str, period: str):
    if asset:
        prices = await _ensure_prices(db, asset, period)
        start = _display_start(period)
        return [p for p in prices if p.date >= start]

    df = await _fetch_ephemeral(symbol, period)
    return _df_to_price_rows(df, _display_start(period))


async def _compute_or_cached_indicators(
    db: AsyncSession,
    asset: Asset | None,
    symbol: str,
    period: str,
) -> tuple[list[IndicatorResponse], pd.DataFrame | None]:
    """Shared indicator computation with caching.

    Returns (indicator_rows, df_or_none).  ``df_or_none`` is the full
    DataFrame (including warmup) when indicators were freshly computed
    (callers may need it for price rows), or ``None`` when the result
    came from the cache.
    """
    start = _display_start(period)

    if asset:
        loaded_at = price_revisions([asset.id])
        prices = await _ensure_prices(db, asset, period)
        if not prices:
            return [], None
        last_date = prices[-1].date

        # Looked up at the current revision, stored at the one from before the
        # load: rows that a write overtook are never found again.
        cache_key = (symbol, period, last_date, loaded_at)
        cached = _indicator_cache.get_value((symbol, period, last_date, price_revisions([asset.id])))
        if cached is not None:
            return cached, None

        prices = await _ensure_warmup_prices(db, asset, prices, start)
        df = prices_to_df(prices)
    else:
        cache_key = None
        df = await _fetch_ephemeral(symbol, period, warmup=True)

    venue = AssetRef(symbol).venue
    sessions = venue.session_dates_for_index(df.index) if venue else None
    rows = _df_to_indicator_rows(compute_indicators(df, session_dates=sessions), start)

    # Merge cached fundamentals; background-fetch on miss (non-blocking)
    merge_fundamentals_into_rows(symbol, rows)

    if cache_key:
        _indicator_cache.set_value(cache_key, rows)

    return rows, df


async def get_indicators(db: AsyncSession, asset: Asset | None, symbol: str, period: str):
    rows, _ = await _compute_or_cached_indicators(db, asset, symbol, period)
    return rows


async def get_detail(db: AsyncSession, asset: Asset | None, symbol: str, period: str):
    start = _display_start(period)

    indicator_rows, df = await _compute_or_cached_indicators(db, asset, symbol, period)

    if asset:
        if df is not None:
            # Freshly computed — we have the full warmup DF; filter price rows
            price_rows = _df_to_price_rows(df, start)
        else:
            # Cache hit — fetch display prices from DB directly
            prices = await _ensure_prices(db, asset, period)
            price_rows = [p for p in prices if p.date >= start]
    else:
        # Ephemeral — df was computed fresh, use it for price rows
        price_rows = _df_to_price_rows(df, start)

    return AssetDetailResponse(prices=price_rows, indicators=indicator_rows)


async def refresh_prices(db: AsyncSession, asset: Asset, period: str):
    try:
        count = await sync_asset_prices(db, AssetRef.of(asset), period=period)
    except ValueError:
        raise HTTPException(404, f"No price data available for {asset.symbol}")
    return {"symbol": asset.symbol, "synced": count}
