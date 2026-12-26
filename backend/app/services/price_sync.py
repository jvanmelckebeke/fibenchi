"""Sync price data from the configured price provider to the database."""

import logging
from datetime import date
from typing import NamedTuple

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import AssetRef
from app.domain.market_state import is_session_forming
from app.repositories.asset_repo import AssetRepository
from app.repositories.price_repo import PriceRepository
from app.services.companion_pulse_service import invalidate_pulse_cache
from app.services.compute.group import invalidate_indicator_cache
from app.services.move_scale_service import invalidate_move_scale_cache
from app.services.price_providers import PriceProvider, get_price_provider

logger = logging.getLogger(__name__)

# The frontend's σ-Move (vnr) only trusts a stored daily bar when its close
# reconciles with the live quote — within this tolerance of either the current
# price (same session) or the previous close (prior session).
#
# This is the source of truth for both languages: ``scripts/
# export_shared_constants.py`` reflects it into
# ``frontend/src/lib/generated/backend-constants.ts``, and CI fails if that
# artifact goes stale. Change the number here and re-export; never edit the
# generated file.
SESSION_MATCH_TOL = 0.005  # 0.5%

# "Is the current session's daily bar still forming?" now comes from the
# shared market-state trait table (is_session_forming): in REGULAR the trailing
# bar Yahoo returns is a live partial regardless of whether it momentarily
# matches the live price; every other state (PRE/PREPRE before the open,
# POST/POSTPOST/CLOSED after it) leaves a settled daily bar we reconcile.


def _reconciles(a: float | None, b: float | None, tol: float = SESSION_MATCH_TOL) -> bool:
    """True when ``a`` is within ``tol`` (relative) of ``b``."""
    if a is None or b is None or b == 0:
        return False
    return abs(a - b) / abs(b) <= tol


def drop_unsettled_last_bar(
    df: pd.DataFrame,
    price: float | None,
    previous_close: float | None,
    market_state: str | None,
    symbol: str | None = None,
    session_date: date | None = None,
) -> pd.DataFrame:
    """Drop a trailing daily bar that reflects an in-progress / unsettled session.

    Yahoo's daily history appends a live, still-forming bar for the current
    session, and a sync running mid-session (or before Yahoo settles the bar
    after a market's close) persists that partial value. Once the price moves
    on, the stored close matches neither the live price nor the previous close,
    so the frontend blanks σ-Move (the ``behind`` case in ``resolveSigma``,
    ``frontend/src/lib/sigma.ts``).

    This keeps the daily table to *completed* sessions. The last bar is dropped
    when it is identifiably the current session (its predecessor equals the
    quote's previous close) AND it is not yet final — either because the market
    is still open (``market_state`` active; the partial matches the live price
    now but will drift) or because the market has closed but Yahoo's daily bar
    has not settled to the live close. The remaining most-recent bar is then the
    last completed close, which always reconciles, letting the frontend
    recompute σ-Move live from the quote.

    ``session_date`` is the current session's exchange-local date (from the
    quote). When known, it disambiguates the one case the close heuristic can't:
    if Yahoo's daily feed hasn't appended today's forming bar yet, the trailing
    row is a *completed* prior session whose own predecessor can still fall
    within tol of ``previous_close`` (a flat prior day) — which would otherwise
    misfire the drop and discard a real completed bar. A trailing bar dated
    before the session is therefore kept.

    A no-op (returns ``df`` unchanged) when the quote is missing, the frame is
    too short to have a predecessor, the last bar is already a completed prior
    session, or a closed session's bar has settled to the live price.
    """
    if len(df) < 2 or price is None or previous_close is None:
        return df

    last_close = float(df.iloc[-1]["close"])
    prev_bar_close = float(df.iloc[-2]["close"])
    last_bar_dt = df.index[-1]
    last_bar_date = _index_date(last_bar_dt)

    # The bar's own date, where we have it, settles which session it is —
    # direct evidence, so it is consulted before the close heuristic rather
    # than behind it. This check must also stay *ahead* of the early return
    # below. Placed after it, it never runs when the predecessor doesn't match
    # `previous_close` (e.g. an interior hole right before today), and a
    # still-forming partial gets persisted as a completed close.
    if session_date is not None and isinstance(last_bar_date, date):
        if last_bar_date < session_date:
            # Yahoo simply hasn't appended today's forming bar yet: this row is
            # a completed prior session, not an unsettled one.
            return df
        if is_session_forming(market_state):
            logger.debug(
                "%s: dropping trailing %s bar (dated the live session, market open)",
                symbol or "?",
                last_bar_dt,
            )
            return df.iloc[:-1]
        if _reconciles(last_close, price):
            return df  # closed and settled to the live close
        logger.info(
            "%s: dropping trailing %s bar (dated the live session; market %s; close=%s hasn't settled to quote %s)",
            symbol or "?",
            last_bar_dt,
            market_state,
            last_close,
            price,
        )
        return df.iloc[:-1]

    # No session date (degraded quote): fall back to identifying the current
    # session by its predecessor matching the quote's previous close.
    if not _reconciles(prev_bar_close, previous_close):
        return df

    # An open session's bar is always a live partial — drop it even though it
    # matches the live price right now, because it will drift as trading goes on.
    if is_session_forming(market_state):
        logger.debug(
            "%s: dropping trailing %s bar (session open; close=%s, live=%s)",
            symbol or "?",
            df.index[-1],
            last_close,
            price,
        )
        return df.iloc[:-1]

    # Market closed: keep the bar once it has settled to the live close; drop it
    # while Yahoo's daily feed still lags the (already-settled) quote.
    if _reconciles(last_close, price):
        return df

    # Noteworthy: this leaves the symbol without its latest session's bar. Once
    # the quote's previous_close rolls at the next open, the remaining stored
    # bar reconciles with nothing and σ-Move blanks until a sync stores it.
    logger.info(
        "%s: dropping trailing %s bar (market %s; close=%s hasn't settled to quote %s)",
        symbol or "?",
        df.index[-1],
        market_state,
        last_close,
        price,
    )
    return df.iloc[:-1]


# A per-symbol reconciliation anchor: (price, previous_close, market_state,
# session_date). ``session_date`` is the exchange-local date of the live
# session, used to keep a completed bar Yahoo's feed hasn't superseded yet.
class Anchor(NamedTuple):
    """What the live quote says about a symbol's current session."""

    price: float | None
    previous_close: float | None
    market_state: str | None
    session_date: date | None


_NO_ANCHOR = Anchor(None, None, None, None)


def _index_date(label) -> date:
    """The calendar date of a frame index label, which may be a timestamp."""
    return label.date() if hasattr(label, "date") else label


def _as_date(value: str | None) -> date | None:
    """Parse an ISO date string (from a quote's ``session_date``) to a date."""
    if not value:
        return None
    try:
        return date.fromisoformat(value)
    except ValueError:
        return None


async def _quote_anchors(
    provider: PriceProvider,
    symbols: list[str],
) -> dict[str, Anchor]:
    """Fetch ``{symbol: (price, previous_close, market_state, session_date)}``.

    Best-effort: a quote-fetch failure degrades to the anchorless guard in
    ``_drop_and_persist`` (store settled bars, withhold a possible live
    partial) rather than aborting the sync.
    """
    if not symbols:
        return {}
    try:
        quotes = await provider.batch_fetch_quotes(symbols)
    except Exception:
        logger.warning(
            "Quote fetch for settlement check failed; storing settled bars only",
            exc_info=True,
        )
        return {}
    return {q.symbol: Anchor(q.price, q.previous_close, q.market_state, _as_date(q.session_date)) for q in quotes}


def _drop_unanchored_trailing_bar(df: pd.DataFrame, ref: AssetRef) -> pd.DataFrame:
    """Anchorless fallback for ``drop_unsettled_last_bar``: drop a trailing bar
    that *could* be the current session's live partial.

    Without a quote there is nothing to reconcile against, so the one bar that
    can be partial — the trailing bar dated on the venue's current local date
    (or later, for a stray future-dated row) — is not persisted. Every earlier
    bar is a settled prior session and stores as usual. The withheld bar is
    picked up by a later sync or heal once an anchor is available or the
    session has long closed. Venue unknown → the server's own date, which can
    only over-withhold by a few hours around midnight.
    """
    if df.empty:
        return df
    last_dt = df.index[-1]
    last_date = _index_date(last_dt)
    venue = getattr(ref, "venue", None)
    today = (venue.local_date() if venue is not None else None) or date.today()
    if last_date < today:
        return df
    logger.info(
        "%s: withholding trailing %s bar (no quote anchor; may be a live partial)",
        ref,
        df.index[-1],
    )
    return df.iloc[:-1]


# How stale the fetched frame's last bar may be before a purge is no longer
# safe. Every path into ``_drop_and_persist`` fetches *to now*, so a frame
# ending days ago means the provider truncated rather than that the market was
# quiet — and rows "past the end" of a truncated frame are real data, not
# orphans. Wide enough to cover a long weekend plus a holiday.
PURGE_FRESHNESS_DAYS = 5


def _frame_reaches_present(df: pd.DataFrame, ref: AssetRef) -> bool:
    """Whether the fetched frame is authoritative about *now*.

    Only then can "the DB holds a row past this frame's last bar" be read as
    "that row is an orphan" rather than "the provider gave us a short answer".
    """
    if df.empty:
        return False
    last_dt = df.index[-1]
    last_date = _index_date(last_dt)
    if not isinstance(last_date, date):
        return False
    venue = getattr(ref, "venue", None)
    today = (venue.local_date() if venue is not None else None) or date.today()
    return (today - last_date).days <= PURGE_FRESHNESS_DAYS


async def _drop_and_persist(
    db: AsyncSession,
    ref: AssetRef,
    df: pd.DataFrame,
    anchor: Anchor,
) -> int:
    """Drop the trailing unsettled bar (if any), upsert the rest, and purge any
    stale copy left behind. Returns the number of rows upserted.

    A partial persisted by an earlier (e.g. quote-degraded) sync lingers in the
    DB — upsert only touches the rows it received, so it can never clear one it
    no longer has. That orphan keeps ``get_latest_closes`` returning an
    unreconciled close and blanks σ-Move for the whole session. Delete any row
    past the last kept bar so the settled data is authoritative.

    The purge needs proof that this frame is authoritative about the present,
    or a truncated provider response would delete real data. Two independent
    proofs, either sufficient:

    * **A bar was dropped.** ``drop_unsettled_last_bar`` only fires on a bar it
      identified as the *current* session, so the frame demonstrably reached it.
    * **The frame is fresh.** Its last bar is within ``PURGE_FRESHNESS_DAYS``.

    Gating on the first alone — as this did — meant an orphan whose date the
    provider had stopped reporting was never purged: nothing was dropped, so
    nothing was deleted, and ``heal_unreconciled_prices`` re-ran this same path
    and no-opped identically, forever.
    """
    price, previous_close, market_state, session_date = anchor
    if price is None or previous_close is None:
        # No anchor (quote batch failed / symbol missing from it). Failing
        # fully open here stores every open market's live partial as that
        # session's close, portfolio-wide. Persist the settled bars but
        # withhold a trailing current-session bar — and never purge: without a
        # quote, a stored later row can't be proven stale.
        return await _upsert_prices(db, ref, _drop_unanchored_trailing_bar(df, ref))
    kept = drop_unsettled_last_bar(
        df,
        price,
        previous_close,
        market_state,
        symbol=ref,
        session_date=session_date,
    )
    count = await _upsert_prices(db, ref, kept)
    dropped = len(kept) < len(df)
    if not kept.empty and (dropped or _frame_reaches_present(df, ref)):
        last_kept = kept.index[-1]
        last_kept = _index_date(last_kept)
        removed = await PriceRepository(db).delete_prices_after(ref.id, last_kept)
        if removed:
            _invalidate_price_caches(ref)
        if removed and not dropped:
            logger.info(
                "%s: purged %d orphaned row(s) after %s — the provider no longer "
                "reports them and this frame is current",
                ref,
                removed,
                last_kept,
            )
    return count


async def _persist_symbol(
    db: AsyncSession,
    ref: AssetRef,
    df: pd.DataFrame,
    anchor: Anchor,
) -> int | None:
    """Persist one symbol's frame, isolating its failure from the rest of the run.

    ``sync_all_prices`` shares one session across every symbol, and each symbol
    commits independently (``_drop_and_persist`` upserts then purges, both of
    which commit). Without this guard a single symbol raising — a malformed frame
    or a mid-transaction DB error — aborts the whole nightly refresh, leaving
    every symbol after it stale until the next run. On failure we roll back so a
    half-applied transaction can't poison the session for the following symbols
    (only the failed symbol's uncommitted work is discarded; prior symbols have
    already committed) and return ``None`` to skip it.
    """
    try:
        return await _drop_and_persist(db, ref, df, anchor)
    except Exception:
        logger.warning("Persisting prices for %s failed; skipping", ref, exc_info=True)
        await db.rollback()
        return None


async def sync_asset_prices(
    db: AsyncSession,
    ref: AssetRef,
    period: str = "3mo",
    anchor: Anchor | None = None,
) -> int:
    """Fetch and upsert price data for a single asset. Returns number of rows upserted.

    ``anchor`` lets a caller that already holds the symbol's reconciliation
    anchor (e.g. the price-heal loop, which batch-fetched every quote) pass it
    in, avoiding a redundant per-symbol quote round-trip.
    """
    provider = get_price_provider()
    df = await provider.fetch_history(ref, period=period)
    if anchor is None:
        anchor = (await _quote_anchors(provider, [ref])).get(ref, _NO_ANCHOR)
    return await _drop_and_persist(db, ref, df, anchor)


async def sync_asset_prices_range(db: AsyncSession, ref: AssetRef, start: date, last: date) -> int:
    """Fetch and upsert price data for a date range. Returns number of rows upserted.

    ``start`` and ``last`` are both included.

    A range that stops short of today is upserted as is: its bars are settled,
    and it says nothing about later rows, so it must never purge them.

    A range that reaches today can include the current session's still-forming
    bar, exactly like a period fetch — this path used to upsert it raw, so any
    display/warmup backfill during market hours stored a live partial that
    drifted from the quote and blanked σ-Move for the rest of the session.
    Routing through the same anchor + drop + purge as ``sync_asset_prices``
    closes that hole.
    """
    provider = get_price_provider()
    df = await provider.fetch_history(ref, start=start, last=last)
    if last < date.today():
        return await _upsert_prices(db, ref, df)
    anchor = (await _quote_anchors(provider, [ref])).get(ref, _NO_ANCHOR)
    return await _drop_and_persist(db, ref, df, anchor)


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
    anchors = await _quote_anchors(provider, symbols)

    counts = {}
    for sym, df in data.items():
        ref = refs.get(sym)
        if ref:
            count = await _persist_symbol(db, ref, df, anchors.get(sym, _NO_ANCHOR))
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
            count = await _persist_symbol(db, refs[sym], df, anchors.get(sym, _NO_ANCHOR))
            if count is not None:
                counts[sym] = count

    return counts


async def _upsert_prices(db: AsyncSession, ref: AssetRef, df: pd.DataFrame) -> int:
    """Upsert price rows from a DataFrame. Returns row count.

    Every write path funnels through here.
    """
    count = await PriceRepository(db).upsert_prices(ref, df)
    if count:
        _invalidate_price_caches(ref)
    return count


async def delete_stored_bars(db: AsyncSession, ref: AssetRef, dates: list[date]) -> int:
    """Delete the bars on ``dates``. Returns row count."""
    removed = await PriceRepository(db).delete_prices_on(ref.id, dates)
    if removed:
        _invalidate_price_caches(ref)
    return removed


def _invalidate_price_caches(ref: AssetRef) -> None:
    """Tell the caches built on stored prices that a symbol's series changed.

    Their keys can't notice a corrected value, a backfilled interior session or
    a deleted bar on their own.
    """
    invalidate_indicator_cache([ref])
    invalidate_pulse_cache([ref])
    invalidate_move_scale_cache([ref])
