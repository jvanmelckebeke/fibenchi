"""Fetch price data from the configured provider and store it."""

import logging
from datetime import date

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import AssetRef
from app.domain.session_quote import SessionQuote, drop_unsettled
from app.repositories.asset_repo import AssetRepository
from app.services.price_providers import get_price_provider
from app.services.price_store import store_frame

logger = logging.getLogger(__name__)


def _as_date(value: str | None) -> date | None:
    """Parse an ISO date string (from a quote's ``session_date``) to a date."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


async def fetch_session_quotes(symbols: list[str]) -> dict[str, SessionQuote]:
    """``{symbol: SessionQuote}``, empty when the fetch fails.

    Best-effort: without a quote ``store_frame`` withholds a possible live
    partial and deletes nothing, which beats aborting the sync.
    """
    if not symbols:
        return {}
    try:
        quotes = await get_price_provider().batch_fetch_quotes(symbols)
    except Exception:
        logger.warning("Quote fetch failed; going on without quotes", exc_info=True)
        return {}
    return {q.symbol: SessionQuote(q.price, q.previous_close, q.market_state, _as_date(q.session_date)) for q in quotes}


async def _persist_symbol(
    db: AsyncSession,
    ref: AssetRef,
    df: pd.DataFrame,
    quote: SessionQuote | None,
) -> int | None:
    """Persist one symbol's frame, isolating its failure from the rest of the run.

    ``sync_all_prices`` shares one session across every symbol, and each symbol
    commits independently (``store_frame`` upserts then deletes, both of
    which commit). Without this guard a single symbol raising — a malformed frame
    or a mid-transaction DB error — aborts the whole nightly refresh, leaving
    every symbol after it stale until the next run. On failure we roll back so a
    half-applied transaction can't poison the session for the following symbols
    (only the failed symbol's uncommitted work is discarded; prior symbols have
    already committed) and return ``None`` to skip it.
    """
    try:
        return await store_frame(db, ref, df, quote)
    except Exception:
        logger.warning("Persisting prices for %s failed; skipping", ref, exc_info=True)
        await db.rollback()
        return None


async def sync_asset_prices(
    db: AsyncSession,
    ref: AssetRef,
    period: str = "3mo",
    quote: SessionQuote | None = None,
) -> int:
    """Fetch and upsert price data for a single asset. Returns number of rows upserted.

    A caller that already holds the symbol's quote (the price heal, which
    batch-fetched every one) passes it in to save a round-trip.
    """
    df = await get_price_provider().fetch_history(ref, period=period)
    if quote is None:
        quote = (await fetch_session_quotes([ref])).get(ref)
    return await store_frame(db, ref, df, quote)


async def sync_unstored_asset_prices(db: AsyncSession, ref: AssetRef, period: str) -> int | None:
    """``sync_asset_prices`` for an asset with no stored bar.

    ``None`` when all Yahoo has is the first session's bar and it was withheld
    as unsettled, so the caller can tell that from a symbol without data, which
    is ``0``.
    """
    try:
        df = await get_price_provider().fetch_history(ref, period=period)
    except ValueError:
        return 0
    quote = (await fetch_session_quotes([ref])).get(ref)
    count = await store_frame(db, ref, df, quote)
    if len(df) == 1 and drop_unsettled(df, ref, quote).empty:
        return None
    return count


async def sync_asset_prices_range(db: AsyncSession, ref: AssetRef, start: date, last: date) -> int:
    """Fetch and upsert price data for a date range. Returns number of rows upserted.

    ``start`` and ``last`` are both included.

    A range that stops short of today says nothing about later bars, so it gets
    no quote and only writes. One that reaches today can hold the forming bar.
    """
    df = await get_price_provider().fetch_history(ref, start=start, last=last)
    quote = None if last < date.today() else (await fetch_session_quotes([ref])).get(ref)
    return await store_frame(db, ref, df, quote)


async def sync_all_prices(db: AsyncSession, period: str = "1y") -> dict[str, int]:
    """Fetch and upsert prices for all tracked assets. Returns {symbol: count}."""
    assets = await AssetRepository(db).list_all()

    if not assets:
        return {}

    # Detached refs, captured while the rows are live: the per-symbol loop
    # below commits and may roll back, either of which expires ORM instances.
    refs = {a.symbol: AssetRef.of(a) for a in assets}
    symbols = list(refs)
    provider = get_price_provider()
    data = await provider.batch_fetch_history(symbols, period=period)
    quotes = await fetch_session_quotes(symbols)

    counts = {}
    for sym, df in data.items():
        ref = refs.get(sym)
        if ref:
            count = await _persist_symbol(db, ref, df, quotes.get(sym))
            if count is not None:
                counts[sym] = count

    # The batch response silently omits symbols Yahoo hiccupped on; without a
    # retry those stay stale until the next scheduled run (up to a full day).
    missing = [s for s in symbols if s not in data]
    if missing and not data:
        logger.error(
            "Batch history returned no data for all %d symbols; skipping per-symbol retries",
            len(symbols),
        )
    elif missing:
        logger.warning(
            "Batch history missing %d/%d symbols; retrying individually: %s",
            len(missing),
            len(symbols),
            ", ".join(sorted(missing)),
        )
        for sym in missing:
            try:
                df = await provider.fetch_history(sym, period=period)
            except Exception:
                logger.warning("Retry fetch for %s failed", sym, exc_info=True)
                continue
            if df is None or df.empty:
                logger.warning("Retry fetch for %s returned no data", sym)
                continue
            count = await _persist_symbol(db, refs[sym], df, quotes.get(sym))
            if count is not None:
                counts[sym] = count

    return counts
