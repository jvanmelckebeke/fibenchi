"""Tests for the price_sync service (sync orchestration and upsert logic)."""

import logging
from datetime import date, timedelta
from functools import partial
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from yahooquery import Ticker

from app.domain import AssetRef
from app.models import Asset, AssetType, PriceHistory
from app.repositories.price_repo import PriceRepository
from app.schemas.quote import Quote
from app.services.price_providers.yahoo import YahooPriceProvider
from app.services.price_sync import (
    sync_all_prices,
    sync_asset_prices,
    sync_asset_prices_range,
)
from app.services.yahoo import yahoo_client
from tests.services.yahoo_fakes import RecordedSession, edited_chart

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _make_df(n=10, base_price=100.0):
    """Create a minimal OHLCV DataFrame."""
    dates = pd.bdate_range("2025-01-02", periods=n)
    return pd.DataFrame(
        {
            "open": [base_price] * n,
            "high": [base_price + 1] * n,
            "low": [base_price - 1] * n,
            "close": [base_price + 0.5] * n,
            "volume": [1_000_000] * n,
        },
        index=dates,
    )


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


async def _stored_closes(db, asset) -> list[float]:
    return [p.close for p in await PriceRepository(db).list_by_asset(asset.id)]


def _mock_provider(**overrides):
    """Create a mock PriceProvider with async method stubs."""
    provider = MagicMock()
    provider.fetch_history = AsyncMock(return_value=overrides.get("fetch_history", _make_df()))
    provider.batch_fetch_history = AsyncMock(return_value=overrides.get("batch_fetch_history", {}))
    provider.batch_fetch_quotes = AsyncMock(return_value=overrides.get("batch_fetch_quotes", []))
    return provider


# --- sync_asset_prices ---


async def test_sync_calls_fetch_with_period(db):
    """sync_asset_prices passes the period to fetch_history."""
    asset = Asset(symbol="TEST", name="Test", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()

    mock_prov = _mock_provider()
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        count = await sync_asset_prices(db, AssetRef.of(asset), period="6mo")

    mock_prov.fetch_history.assert_awaited_once_with("TEST", period="6mo")
    assert count == 10
    assert len(await PriceRepository(db).list_by_asset(asset.id)) == 10


async def test_sync_returns_upsert_count(db):
    """Return value is the number of rows written."""
    asset = Asset(symbol="X", name="X", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()

    mock_prov = _mock_provider()
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        assert await sync_asset_prices(db, AssetRef.of(asset)) == 10


# --- sync_asset_prices_range ---


async def test_sync_range_passes_dates(db):
    """sync_asset_prices_range passes start/last to fetch_history."""
    asset = Asset(symbol="RNG", name="Range", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()

    start, end = date(2025, 1, 1), date(2025, 6, 30)
    mock_prov = _mock_provider()
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        count = await sync_asset_prices_range(db, AssetRef.of(asset), start, end)

    mock_prov.fetch_history.assert_awaited_once_with("RNG", start=start, last=end)
    assert count == 10


async def test_sync_range_past_skips_quote_roundtrip(db):
    """A purely historical range contains only settled bars — no anchor fetch."""
    asset = Asset(symbol="RNG", name="Range", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()

    mock_prov = _mock_provider()
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_asset_prices_range(db, AssetRef.of(asset), date(2025, 1, 1), date(2025, 6, 30))

    mock_prov.batch_fetch_quotes.assert_not_awaited()


async def test_sync_range_to_today_drops_unsettled_bar(db):
    """A range reaching today goes through the same drop guard as period syncs.

    Regression for the σ-Move blanking incident: a 1y detail-view backfill
    during EU market hours stored the live partial bar raw, which then drifted
    from the quote and blanked σ-Move for every affected symbol.
    """
    asset = Asset(symbol="MT.AS", name="ArcelorMittal", type=AssetType.STOCK, currency="EUR")
    db.add(asset)
    await db.flush()

    # Last close is today's live partial; its predecessor equals previous_close.
    df = _df_from_closes([60.0, 64.44, 63.10])
    quotes = [Quote(**{"symbol": "MT.AS", "price": 64.28, "previous_close": 64.44, "market_state": "REGULAR"})]
    mock_prov = _mock_provider(fetch_history=df, batch_fetch_quotes=quotes)

    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_asset_prices_range(db, AssetRef.of(asset), date(2026, 1, 1), date.today())

    assert await _stored_closes(db, asset) == [60.0, 64.44]  # partial dropped
    mock_prov.batch_fetch_quotes.assert_awaited_once()


async def test_sync_range_to_today_without_quote_stores_settled_bars(db):
    """Anchor unavailable → settled (historical) bars still store in full.

    The anchorless guard (#586) only withholds a trailing bar dated on the
    current session; this frame ends in Jan 2025, so nothing is withheld.
    """
    asset = Asset(symbol="MT.AS", name="ArcelorMittal", type=AssetType.STOCK, currency="EUR")
    db.add(asset)
    await db.flush()

    df = _df_from_closes([60.0, 64.44, 63.10])
    mock_prov = _mock_provider(fetch_history=df, batch_fetch_quotes=[])

    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_asset_prices_range(db, AssetRef.of(asset), date(2026, 1, 1), date.today())

    assert await _stored_closes(db, asset) == [60.0, 64.44, 63.10]


async def test_sync_range_ending_yesterday_keeps_the_stored_bar_of_today(db):
    """Such a fetch says nothing about today."""
    asset = Asset(symbol="RNG", name="Range", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()
    db.add(PriceHistory(asset_id=asset.id, date=date.today(), open=1, high=1, low=1, close=103.0, volume=0))
    await db.commit()

    df = _df_ending(date.today() - timedelta(days=1), [100.0, 101.0, 102.0])
    quotes = [Quote(symbol="RNG", price=103.0, previous_close=102.0, market_state="CLOSED")]
    mock_prov = _mock_provider(fetch_history=df, batch_fetch_quotes=quotes)

    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_asset_prices_range(
            db, AssetRef.of(asset), date.today() - timedelta(days=30), date.today() - timedelta(days=1)
        )

    latest = await PriceRepository(db).get_latest_closes([asset.id])
    assert latest[asset.id][0] == date.today()


# --- sync_all_prices ---


async def test_sync_all_fetches_batch(db):
    """sync_all_prices calls batch_fetch_history for all assets in DB."""
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    a2 = Asset(symbol="MSFT", name="Microsoft", type=AssetType.STOCK, currency="USD")
    db.add_all([a1, a2])
    await db.commit()

    mock_data = {"AAPL": _make_df(), "MSFT": _make_df()}
    mock_prov = _mock_provider(batch_fetch_history=mock_data)
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        counts = await sync_all_prices(db, period="1y")

    # Verify batch_fetch_history was called with both symbols
    call_args = mock_prov.batch_fetch_history.call_args
    assert set(call_args[0][0]) == {"AAPL", "MSFT"}
    assert call_args[1]["period"] == "1y"
    assert counts == {"AAPL": 10, "MSFT": 10}


async def test_sync_all_empty_db(db):
    """No assets in DB returns empty dict."""
    counts = await sync_all_prices(db)
    assert counts == {}


async def test_sync_all_skips_unknown_symbols(db):
    """Symbols returned by the provider but not in DB are ignored."""
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    db.add(a1)
    await db.commit()

    # Provider returns data for AAPL and an unknown EXTRA symbol
    mock_data = {"AAPL": _make_df(), "EXTRA": _make_df()}
    mock_prov = _mock_provider(batch_fetch_history=mock_data)
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        counts = await sync_all_prices(db, period="1y")

    assert "AAPL" in counts
    assert "EXTRA" not in counts


async def test_sync_all_retries_symbols_missing_from_batch(db, caplog):
    """Symbols Yahoo silently omits from the batch response are retried one by one."""
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    a2 = Asset(symbol="PRY.MI", name="Prysmian", type=AssetType.STOCK, currency="EUR")
    db.add_all([a1, a2])
    await db.commit()

    # Batch response only contains AAPL; PRY.MI must come from the per-symbol retry.
    mock_prov = _mock_provider(batch_fetch_history={"AAPL": _make_df()})
    with (
        patch("app.services.price_sync.get_price_provider", return_value=mock_prov),
        caplog.at_level(logging.WARNING, logger="app.services.price_sync"),
    ):
        counts = await sync_all_prices(db, period="1y")

    mock_prov.fetch_history.assert_awaited_once_with("PRY.MI", period="1y")
    assert counts == {"AAPL": 10, "PRY.MI": 10}
    assert "PRY.MI" in caplog.text


async def test_sync_all_no_retry_when_batch_entirely_empty(db, caplog):
    """A fully empty batch (breaker open / Yahoo down) is not retried per symbol."""
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    a2 = Asset(symbol="MSFT", name="Microsoft", type=AssetType.STOCK, currency="USD")
    db.add_all([a1, a2])
    await db.commit()

    mock_prov = _mock_provider(batch_fetch_history={})
    with (
        patch("app.services.price_sync.get_price_provider", return_value=mock_prov),
        caplog.at_level(logging.ERROR, logger="app.services.price_sync"),
    ):
        counts = await sync_all_prices(db)

    mock_prov.fetch_history.assert_not_awaited()
    assert counts == {}
    assert "no data" in caplog.text


async def test_sync_all_subunit_venue_survives_a_dropped_quote(db, caplog):
    """A .L symbol skipped for want of a basis still gets its per-symbol retry.

    Goes through the real Yahoo client rather than a mock provider: the batch
    skips RR.L for want of a currency, so the retry fetches it on its own, which
    raises, and the sync moves on without storing a pence frame as pounds.
    """
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    a2 = Asset(symbol="RR.L", name="Rolls-Royce", type=AssetType.STOCK, currency="GBP")
    db.add_all([a1, a2])
    await db.commit()

    session = RecordedSession(replies={"RR.L": edited_chart(currency=None)})
    yahoo_client._invalidate_session()
    with (
        patch("app.services.yahoo.client.Ticker", partial(Ticker, session=session)),
        patch("app.services.price_sync.get_price_provider", return_value=YahooPriceProvider()),
        caplog.at_level(logging.WARNING, logger="app.services.price_sync"),
    ):
        counts = await sync_all_prices(db, period="1y")
    yahoo_client._invalidate_session()

    assert "RR.L" not in counts
    assert "Retry fetch for RR.L failed" in caplog.text
    assert await _stored_closes(db, a2) == []


async def test_sync_all_retry_failure_is_non_fatal(db):
    """A failing per-symbol retry doesn't abort the sync of other symbols."""
    a1 = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    a2 = Asset(symbol="KOG.OL", name="Kongsberg", type=AssetType.STOCK, currency="NOK")
    db.add_all([a1, a2])
    await db.commit()

    mock_prov = _mock_provider(batch_fetch_history={"AAPL": _make_df()})
    mock_prov.fetch_history = AsyncMock(side_effect=Exception("boom"))
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        counts = await sync_all_prices(db)

    assert counts == {"AAPL": 10}


async def test_sync_all_main_loop_failure_is_non_fatal(db):
    """A symbol raising during persist in the main batch loop doesn't abort the
    rest of the run, and its half-applied transaction is rolled back so it can't
    poison the symbols that follow it on the shared session."""
    db.add_all(
        [
            Asset(symbol="BAD", name="Bad", type=AssetType.STOCK, currency="USD"),
            Asset(symbol="GOOD", name="Good", type=AssetType.STOCK, currency="USD"),
        ]
    )
    await db.commit()

    async def fake_persist(_db, ref, _df, _quote):
        if ref.symbol == "BAD":
            raise RuntimeError("boom")
        return 10

    # "BAD" is ordered before "GOOD" in the batch, so GOOD only syncs if the loop
    # survives BAD's failure rather than aborting on it.
    mock_prov = _mock_provider(batch_fetch_history={"BAD": _make_df(), "GOOD": _make_df()})
    with (
        patch("app.services.price_sync.get_price_provider", return_value=mock_prov),
        patch("app.services.price_sync.store_frame", side_effect=fake_persist),
        patch.object(db, "rollback", new_callable=AsyncMock) as mock_rollback,
    ):
        counts = await sync_all_prices(db, period="1y")

    assert counts == {"GOOD": 10}
    assert "BAD" not in counts
    mock_rollback.assert_awaited_once()


async def test_sync_all_drops_unsettled_bar(db):
    """sync_all_prices strips the partial current-session bar before upsert."""
    a1 = Asset(symbol="IBM", name="IBM", type=AssetType.STOCK, currency="USD")
    db.add(a1)
    await db.commit()

    # 3 bars; last (224.14) is today's partial, predecessor (290.23) == prev close.
    mock_data = {"IBM": _df_from_closes([305.0, 290.23, 224.14])}
    quotes = [Quote(**{"symbol": "IBM", "price": 220.84, "previous_close": 290.23, "market_state": "REGULAR"})]
    mock_prov = _mock_provider(batch_fetch_history=mock_data, batch_fetch_quotes=quotes)

    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_all_prices(db, period="1y")

    assert await _stored_closes(db, a1) == [305.0, 290.23]  # the partial is dropped


async def test_sync_all_keeps_settled_bar(db):
    """A closed, settled current-session bar (matches live close) is preserved."""
    a1 = Asset(symbol="MT.AS", name="ArcelorMittal", type=AssetType.STOCK, currency="EUR")
    db.add(a1)
    await db.commit()

    # Market closed (POSTPOST), last bar within tolerance of the settled close.
    mock_data = {"MT.AS": _df_from_closes([57.5, 58.04, 59.0])}
    quotes = [Quote(**{"symbol": "MT.AS", "price": 58.72, "previous_close": 58.04, "market_state": "POSTPOST"})]
    mock_prov = _mock_provider(batch_fetch_history=mock_data, batch_fetch_quotes=quotes)

    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        await sync_all_prices(db, period="1y")

    assert await _stored_closes(db, a1) == [57.5, 58.04, 59.0]  # nothing dropped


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


# --- #635: impossible bars are rejected at the write path --------------------


def _bar(o, h, low, c, vol=1000):
    return {"open": o, "high": h, "low": low, "close": c, "volume": vol}


def test_build_price_rows_rejects_self_contradictory_bars():
    """A wrong value on a date that exists passed every downstream guard: they
    all reason about dates or about the latest bar, never about values."""
    ref = AssetRef("TEST", 1)
    df = pd.DataFrame(
        [
            _bar(100, 105, 99, 102),  # fine
            _bar(100, 95, 99, 97),  # high below low
            _bar(100, 105, -1, 102),  # non-positive
        ],
        index=pd.bdate_range("2025-01-02", periods=3),
    )
    rows = PriceRepository.build_price_rows(ref, df)
    assert [r["date"] for r in rows] == [date(2025, 1, 2)]


def test_build_price_rows_keeps_a_close_outside_its_own_range():
    """Measured: ~1% of real provider bars print an auction close outside the
    intraday range, by up to 4.4% of price. Rejecting those would punch ~182
    holes a year into the series and blank σ-Move after each one — inventing
    the defect this whole batch removed."""
    ref = AssetRef("TEST", 1)
    df = pd.DataFrame(
        [_bar(100, 105, 99, 105.5), _bar(100, 105, 99, 98.5), _bar(105.5, 105, 99, 102)],
        index=pd.bdate_range("2025-01-02", periods=3),
    )
    assert len(PriceRepository.build_price_rows(ref, df)) == 3


def test_build_price_rows_keeps_a_real_crash():
    """Only self-contradiction is rejected, never merely surprising — a market
    that gaps 40% is a market this app exists to show."""
    ref = AssetRef("TEST", 1)
    df = pd.DataFrame(
        [_bar(100, 101, 99, 100), _bar(60, 62, 55, 58)],
        index=pd.bdate_range("2025-01-02", periods=2),
    )
    assert len(PriceRepository.build_price_rows(ref, df)) == 2


def test_build_price_rows_logs_rejected_bars(caplog):
    """A rejected bar leaves a hole, which downstream must be able to explain."""
    ref = AssetRef("TEST", 1)
    df = pd.DataFrame([_bar(100, 95, 99, 97)], index=pd.bdate_range("2025-01-02", periods=1))
    with caplog.at_level(logging.WARNING):
        PriceRepository.build_price_rows(ref, df)
    assert "inconsistent" in caplog.text
    assert "2025-01-02" in caplog.text
