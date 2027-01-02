"""Tests for the prices router (GET /prices, GET /indicators, POST /refresh)."""

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.domain import FIRST_SESSION_UNSETTLED
from app.models import Asset, AssetType
from tests.helpers import daily_date_index, make_yahoo_df, seed_asset_with_prices

pytestmark = pytest.mark.asyncio(loop_scope="function")


# --- GET /prices ---


async def test_get_prices_returns_data(client, db):
    asset = await seed_asset_with_prices(db)
    resp = await client.get(f"/api/assets/{asset.symbol}/prices?period=3mo")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) > 0
    assert set(data[0].keys()) == {"date", "open", "high", "low", "close", "volume"}


async def test_get_prices_period_filtering(client, db):
    """1y returns more data points than 3mo."""
    asset = await seed_asset_with_prices(db)
    resp_3mo = await client.get(f"/api/assets/{asset.symbol}/prices?period=3mo")
    resp_1y = await client.get(f"/api/assets/{asset.symbol}/prices?period=1y")
    assert len(resp_1y.json()) > len(resp_3mo.json())


async def test_get_prices_respects_period_boundary(client, db):
    """All returned dates fall within the requested period."""
    asset = await seed_asset_with_prices(db)
    resp = await client.get(f"/api/assets/{asset.symbol}/prices?period=3mo")
    cutoff = date.today() - timedelta(days=90)
    for row in resp.json():
        assert date.fromisoformat(row["date"]) >= cutoff


async def test_get_prices_ephemeral_symbol(client):
    """Untracked symbol fetches from provider without persisting."""
    from unittest.mock import MagicMock

    mock_df = make_yahoo_df()
    mock_prov = MagicMock()
    mock_prov.fetch_history = AsyncMock(return_value=mock_df)
    with patch("app.services.price_service.get_price_provider", return_value=mock_prov):
        resp = await client.get("/api/assets/UNKNOWN/prices?period=3mo")
    assert resp.status_code == 200
    assert len(resp.json()) > 0


async def test_get_prices_unknown_404(client):
    """Symbol that fails provider fetch returns 404."""
    from unittest.mock import MagicMock

    mock_prov = MagicMock()
    mock_prov.fetch_history = AsyncMock(side_effect=ValueError("No data"))
    with patch("app.services.price_service.get_price_provider", return_value=mock_prov):
        resp = await client.get("/api/assets/XXXX/prices")
    assert resp.status_code == 404


@pytest.mark.parametrize(
    ("bars", "detail"),
    [(1, FIRST_SESSION_UNSETTLED), (0, "No price data available for NEWCO")],
)
async def test_get_detail_without_a_stored_bar(client, db, bars, detail):
    """A first session still open reads differently from a symbol without data."""
    db.add(Asset(symbol="NEWCO", name="NewCo", type=AssetType.STOCK, currency="USD"))
    await db.commit()
    today = date.today()
    frame = make_yahoo_df(n_days=1).set_index(daily_date_index(1, start=today))
    mock_prov = MagicMock()
    # The provider raises rather than returning an empty frame.
    mock_prov.fetch_history = AsyncMock(return_value=frame, side_effect=None if bars else ValueError("No data"))
    mock_prov.batch_fetch_quotes = AsyncMock(
        return_value=[
            MagicMock(
                symbol="NEWCO",
                price=100.0,
                previous_close=90.0,
                market_state="REGULAR",
                session_date=today.isoformat(),
            )
        ]
    )
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        resp = await client.get("/api/assets/NEWCO/detail")
    assert resp.status_code == 404
    assert resp.json()["detail"] == detail


@pytest.mark.parametrize("route", ["prices", "indicators", "detail"])
async def test_failed_backfill_serves_the_stored_bars(client, db, route):
    await seed_asset_with_prices(db, symbol="SHORT", n_days=20)
    mock_prov = MagicMock()
    mock_prov.fetch_history = AsyncMock(side_effect=ValueError("Yahoo unavailable"))
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        resp = await client.get(f"/api/assets/SHORT/{route}?period=1y")
    assert resp.status_code == 200
    assert resp.json()
    mock_prov.fetch_history.assert_awaited()


# --- GET /indicators ---


async def test_get_indicators_fields(client, db):
    """Indicators endpoint returns all expected technical indicator fields."""
    asset = await seed_asset_with_prices(db)
    resp = await client.get(f"/api/assets/{asset.symbol}/indicators?period=3mo")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) > 0
    # Top-level keys: date, close, values
    assert set(data[0].keys()) == {"date", "close", "values"}
    # All registry output fields should be under 'values'
    from app.services.compute.indicators import get_all_output_fields

    expected_fields = set(get_all_output_fields())
    assert set(data[0]["values"].keys()) == expected_fields


async def test_get_indicators_ephemeral(client):
    """Indicators for non-DB symbol uses ephemeral fetch with warmup."""
    from unittest.mock import MagicMock

    mock_df = make_yahoo_df(n_days=120)
    mock_prov = MagicMock()
    mock_prov.fetch_history = AsyncMock(return_value=mock_df)
    with patch("app.services.price_service.get_price_provider", return_value=mock_prov):
        resp = await client.get("/api/assets/UNKNOWN/indicators?period=3mo")
    assert resp.status_code == 200
    assert len(resp.json()) > 0


# --- POST /refresh ---


async def test_refresh_prices(client, db):
    """Refresh triggers sync and returns count."""
    asset = await seed_asset_with_prices(db, n_days=30)
    with patch("app.services.price_service.sync_asset_prices", new_callable=AsyncMock, return_value=42):
        resp = await client.post(f"/api/assets/{asset.symbol}/refresh?period=3mo")
    assert resp.status_code == 200
    assert resp.json() == {"symbol": asset.symbol, "synced": 42}


async def test_refresh_without_provider_data_404(client, db):
    asset = await seed_asset_with_prices(db, n_days=30)
    mock_prov = MagicMock()
    mock_prov.fetch_history = AsyncMock(side_effect=ValueError("No data"))
    with patch("app.services.price_sync.get_price_provider", return_value=mock_prov):
        resp = await client.post(f"/api/assets/{asset.symbol}/refresh?period=3mo")
    assert resp.status_code == 404
    assert resp.json()["detail"] == f"No price data available for {asset.symbol}"


async def test_refresh_nonexistent_404(client):
    resp = await client.post("/api/assets/NOPE/refresh")
    assert resp.status_code == 404
