"""What a live quote says about a stored bar."""

import logging
from datetime import date

import pandas as pd
import pytest

from app.domain import AssetRef
from app.domain.session_quote import SessionQuote, drop_unsettled


def _drop(df, price, previous_close, market_state, symbol="NOVENUE.XX", session_date=None):
    quote = SessionQuote(price, previous_close, market_state, session_date)
    return drop_unsettled(df, AssetRef(symbol), quote)


def _df_from_closes(closes):
    """OHLCV DataFrame with the given trailing close sequence (bdate index)."""
    n = len(closes)
    dates = pd.bdate_range("2025-01-02", periods=n)
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [1_000_000] * n,
        },
        index=dates,
    )


def _df_ending(end, closes):
    """OHLCV frame whose last bar is dated ``end`` (consecutive calendar days)."""
    n = len(closes)
    dates = pd.DatetimeIndex([pd.Timestamp(end) - pd.Timedelta(days=n - 1 - i) for i in range(n)])
    return pd.DataFrame(
        {
            "open": closes,
            "high": [c + 1 for c in closes],
            "low": [c - 1 for c in closes],
            "close": closes,
            "volume": [1_000_000] * n,
        },
        index=dates,
    )


# --- drop_unsettled (settlement reconciliation) ---
#
# The last stored bar must reconcile with the live quote or the frontend blanks
# σ-Move. Each case names a real ticker observed on the watchlist (group 5).


@pytest.mark.parametrize(
    "name,closes,price,prev,state,expect_drop",
    [
        # In-progress US session (REGULAR): partial bar, drop even though it matched
        # the live price at capture — it drifts as the session continues (IBM's case).
        ("IBM open-partial", [305.0, 290.23, 224.14], 220.84, 290.23, "REGULAR", True),
        # Open session whose partial still matches the live price now: still dropped,
        # because keeping it would blank σ-Move once the price moves on (MNST's case).
        ("MNST open", [96.5, 97.07, 97.44], 97.565, 97.07, "REGULAR", True),
        # Closed EU session, Yahoo daily bar not yet settled to the official close.
        ("PRY.MI unsettled", [130.0, 133.35, 137.0], 137.85, 133.35, "POSTPOST", True),
        # Closed session, within 0.5% of the settled close — keep (shows stored vnr).
        ("MT.AS within-tol", [57.5, 58.04, 59.0], 58.72, 58.04, "POSTPOST", False),
        # Closed, exact settled close — keep (Asian bar published overnight: f69ff59).
        ("001440.KS settled", [28500.0, 28300.0, 28000.0], 28000.0, 28300.0, "PREPRE", False),
        # Fully closed session, last bar equals current price — keep.
        ("completed bar", [90.0, 95.0, 100.0], 100.0, 95.0, "CLOSED", False),
    ],
)
def test_drop_unsettled_cases(name, closes, price, prev, state, expect_drop):
    df = _df_from_closes(closes)
    out = _drop(df, price, prev, state)
    if expect_drop:
        assert len(out) == len(df) - 1, name
        assert float(out.iloc[-1]["close"]) == closes[-2], name
    else:
        assert len(out) == len(df), name


def test_drop_unsettled_no_today_bar_kept():
    """Market open but no current-session bar yet (halt): completed bar is kept."""
    # Last bar (100.0) is yesterday's completed close == quote previous_close;
    # its predecessor (98.0) does NOT match previous_close, so it's not treated
    # as an in-progress session even though today's live price (101.0) differs.
    df = _df_from_closes([95.0, 98.0, 100.0])
    out = _drop(df, price=101.0, previous_close=100.0, market_state="REGULAR")
    assert len(out) == len(df)


def test_drop_unsettled_missing_quote_kept():
    """No quote anchors (fetch failed) → store every bar (prior behaviour)."""
    df = _df_from_closes([100.0, 105.0, 130.0])
    assert len(_drop(df, None, None, "REGULAR")) == len(df)
    assert len(_drop(df, 130.0, None, "REGULAR")) == len(df)


def test_drop_unsettled_logs_closed_market_lag(caplog):
    """Dropping a closed session's lagging bar is logged with the symbol.

    This is the path that leaves a symbol without its latest session's bar —
    the state the heal job repairs — so it must be diagnosable from logs.
    """
    df = _df_from_closes([130.0, 133.35, 137.0])
    with caplog.at_level(logging.INFO, logger="app.domain.session_quote"):
        out = _drop(df, 137.85, 133.35, "POSTPOST", symbol="PRY.MI")
    assert len(out) == len(df) - 1
    assert "PRY.MI" in caplog.text
    assert "settled" in caplog.text


def test_drop_unsettled_short_frame_kept():
    """A single-row frame has no predecessor to reconcile — unchanged."""
    df = _df_from_closes([100.0])
    assert len(_drop(df, 120.0, 100.0, "REGULAR")) == 1


# --- drop_unsettled: session-date guard (mid-session Yahoo lag) ---
#
# When Yahoo hasn't appended today's forming bar yet, the trailing row is a
# *completed* prior session whose own predecessor can coincidentally fall within
# tol of previous_close (a flat prior day). The close heuristic alone would drop
# that real bar; the session date keeps it.


def test_drop_unsettled_keeps_completed_bar_before_session():
    """A trailing bar dated before the live session is completed → kept, even
    when its predecessor reconciles with previous_close (the flat-day misfire)."""
    # Last bar (100.0) is yesterday; predecessor (99.8) is within 0.5% of the
    # quote's previous_close (100.0) — the exact coincidence that misfires.
    df = _df_from_closes([100.0, 99.8, 100.0])
    session_date = date(2025, 1, 7)  # after the last bar's date (2025-01-06)
    out = _drop(
        df,
        price=102.0,
        previous_close=100.0,
        market_state="REGULAR",
        session_date=session_date,
    )
    assert len(out) == len(df)  # kept — it is a completed prior session

    # Without the session date the close heuristic can't tell and drops it —
    # this is the latent bug the guard closes.
    out_no_date = _drop(df, 102.0, 100.0, "REGULAR")
    assert len(out_no_date) == len(df) - 1


def test_drop_unsettled_drops_forming_bar_on_session_date():
    """A trailing bar dated on the live session is the forming bar → still dropped."""
    df = _df_from_closes([305.0, 290.23, 224.14])
    out = _drop(
        df,
        price=220.84,
        previous_close=290.23,
        market_state="REGULAR",
        session_date=date(2025, 1, 6),  # == the last bar's date
    )
    assert len(out) == len(df) - 1
    assert float(out.iloc[-1]["close"]) == 290.23


# --- anchorless guard (#586): no quote → withhold a possible live partial ---
#
# Observed 2026-08-05 on staging: a failed quote batch during EU market hours
# made every open-market symbol store its live forming bar as that session's
# close. Without an anchor the trailing bar dated on the venue's current local
# date is withheld; everything earlier is settled and stores as usual.


def test_anchorless_withholds_current_session_bar():
    """A trailing bar dated today (no venue → server date) is withheld."""
    # No venue, so the guard falls back to date.today().
    df = _df_ending(date.today(), [100.0, 101.0, 102.0])
    out = drop_unsettled(df, AssetRef("NOVENUE.XX"), None)
    assert len(out) == len(df) - 1
    assert float(out.iloc[-1]["close"]) == 101.0


def test_anchorless_keeps_settled_bars():
    """A frame ending before today is all settled — nothing withheld."""
    # Two days back: behind "today" in every venue timezone, so the assertion
    # can't flake around midnight for a venue-resolved ref either.
    df = _df_ending(date.today() - pd.Timedelta(days=2), [100.0, 101.0, 102.0])
    assert len(drop_unsettled(df, AssetRef("NOVENUE.XX"), None)) == len(df)
    assert len(drop_unsettled(df, AssetRef("AAPL"), None)) == len(df)


def test_anchorless_empty_frame():
    assert drop_unsettled(pd.DataFrame(), AssetRef("NOVENUE.XX"), None).empty


# --- #635: the session date is direct evidence, so it outranks the heuristic --


def test_drop_unsettled_uses_session_date_when_predecessor_does_not_match():
    """The regression: an interior hole right before today leaves the frame's
    second-to-last bar unmatched with `previous_close`, which used to early-
    return and persist a still-forming partial as a completed close."""
    today = date.today()
    df = _df_ending(today, [90.0, 100.0, 103.0])
    kept = _drop(
        df,
        price=103.0,
        previous_close=101.0,  # predecessor 100.0 != 101.0
        market_state="REGULAR",
        session_date=today,
    )
    assert len(kept) == len(df) - 1


def test_drop_unsettled_drops_a_lagging_bar_dated_the_live_session():
    """Market closed, bar dated today, Yahoo's daily feed still behind the
    quote — drop it rather than store a value that reconciles with nothing."""
    today = date.today()
    df = _df_ending(today, [90.0, 100.0, 103.0])
    kept = _drop(
        df,
        price=108.0,
        previous_close=101.0,  # 103 hasn't settled to 108
        market_state="POSTPOST",
        session_date=today,
    )
    assert len(kept) == len(df) - 1


def test_drop_unsettled_keeps_a_settled_bar_dated_the_live_session():
    today = date.today()
    df = _df_ending(today, [90.0, 100.0, 103.0])
    kept = _drop(
        df,
        price=103.0,
        previous_close=101.0,
        market_state="POSTPOST",
        session_date=today,
    )
    assert len(kept) == len(df)
