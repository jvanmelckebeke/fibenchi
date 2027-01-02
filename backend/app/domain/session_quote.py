"""What a live quote says about a stored daily bar.

Which trailing bar of a fetched frame isn't settled yet, and whether the quote
or the venue's calendar contradicts a bar we hold. No database, no network.
"""

import logging
import math
from datetime import date
from typing import NamedTuple

import pandas as pd

from app.domain.assetref import AssetRef
from app.domain.market_state import is_session_forming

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


# Reflected into the frontend like SESSION_MATCH_TOL.
FIRST_SESSION_UNSETTLED = "The first session hasn't settled yet"


class SessionQuote(NamedTuple):
    """What the live quote says about a symbol's current session."""

    price: float | None
    previous_close: float | None
    market_state: str | None
    session_date: date | None  # exchange-local


def _usable(number: float | None) -> bool:
    """Whether a quote's number can be compared with at all."""
    return number is not None and math.isfinite(number) and number != 0


def _reconciles(a: float | None, b: float | None) -> bool:
    """True when ``a`` is within ``SESSION_MATCH_TOL`` (relative) of ``b``."""
    if a is None or not _usable(b):
        return False
    return abs(a - b) / abs(b) <= SESSION_MATCH_TOL


def _index_date(label) -> date:
    """The calendar date of a frame index label, which may be a timestamp."""
    return label.date() if hasattr(label, "date") else label


def matches_quote(quote: SessionQuote, close: float) -> bool:
    """Whether ``close`` matches the quote's live price or its previous close."""
    return _reconciles(close, quote.price) or _reconciles(close, quote.previous_close)


def contradicts(quote: SessionQuote, ref: AssetRef, bar_date: date, close: float) -> bool | None:
    """Whether a stored bar is wrong by the quote or the venue's calendar.

    ``None`` when neither can judge it. A bar may only be deleted on ``True``.

    A bar dated after the quote's session is judged by the calendar and not by
    the quote, because Yahoo's quote can go back a session: a session that did
    take place keeps its bar until a quote of that session judges it.
    """
    session = quote.session_date
    if session is None:
        return None
    if bar_date == session:
        if is_session_forming(quote.market_state):
            return True  # a forming bar is never stored
        return not _reconciles(close, quote.price) if _usable(quote.price) else None

    venue = ref.venue
    if venue is None:
        return None
    if bar_date > session:
        today = venue.local_date()
        if today is not None and bar_date > today:
            return True
        return True if venue.is_session(bar_date) is False else None

    previous = venue.previous_session(session)
    if previous is None:
        return None
    if bar_date < previous:
        return False
    if bar_date != previous or not _usable(quote.previous_close):
        return None
    return not _reconciles(close, quote.previous_close)


def drop_unsettled(df: pd.DataFrame, ref: AssetRef, quote: SessionQuote | None) -> pd.DataFrame:
    """``df`` without a trailing bar of a session that isn't final yet.

    Yahoo's daily history appends a live, still-forming bar for the current
    session, and a sync running mid-session (or before Yahoo settles the bar
    after a market's close) would persist that partial value. Once the price
    moves on, the stored close matches neither the live price nor the previous
    close, so the frontend blanks σ-Move (the ``behind`` case in
    ``resolveSigma``, ``frontend/src/lib/sigma.ts``).

    The last bar is dropped when it belongs to the current session AND it is
    not yet final — the market is still open, or it has closed but Yahoo's
    daily bar has not settled to the live close.

    The quote's ``session_date`` says which session the bar is. Without it the
    bar is taken for the current one when its predecessor matches the previous
    close. The date matters when Yahoo hasn't appended today's bar yet: a
    completed prior session after a flat day would otherwise be dropped.

    Without a quote's price and previous close there is nothing to reconcile
    against, see :func:`_drop_unquoted`.
    """
    if quote is None or quote.price is None or quote.previous_close is None:
        return _drop_unquoted(df, ref)
    if df.empty:
        return df

    price, previous_close, market_state, session_date = quote
    last_close = float(df.iloc[-1]["close"])
    last_label = df.index[-1]
    last_date = _index_date(last_label)

    if session_date is not None and isinstance(last_date, date):
        if last_date < session_date:
            return df
    elif len(df) < 2 or not _reconciles(float(df.iloc[-2]["close"]), previous_close):
        return df

    # An open session's bar is always a live partial — drop it even though it
    # may match the live price right now, because it will drift.
    if is_session_forming(market_state):
        logger.debug("%s: dropping trailing %s bar (session open)", ref, last_label)
        return df.iloc[:-1]

    if _reconciles(last_close, price):
        return df

    # Noteworthy: this leaves the symbol without its latest session's bar until
    # a later sync or heal stores it.
    logger.info(
        "%s: dropping trailing %s bar (market %s; close=%s hasn't settled to quote %s)",
        ref,
        last_label,
        market_state,
        last_close,
        price,
    )
    return df.iloc[:-1]


def _drop_unquoted(df: pd.DataFrame, ref: AssetRef) -> pd.DataFrame:
    """Drop a trailing bar that *could* be the current session's live partial.

    The one bar that can be partial is the trailing one dated on the venue's
    current local date or later. Venue unknown → the server's own date, which
    can only over-withhold by a few hours around midnight.
    """
    if df.empty:
        return df
    venue = ref.venue
    today = (venue.local_date() if venue is not None else None) or date.today()
    if _index_date(df.index[-1]) < today:
        return df
    logger.info("%s: withholding trailing %s bar (no quote; may be a live partial)", ref, df.index[-1])
    return df.iloc[:-1]
