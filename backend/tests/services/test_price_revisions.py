"""A corrected or deleted bar reaches every cache built on stored prices."""

from contextlib import contextmanager
from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pandas as pd
import pytest

from app.domain import AssetRef
from app.models import Asset, AssetType, PriceHistory, Thesis
from app.repositories.price_repo import PriceRepository, price_revisions
from app.services import companion_pulse_service, move_scale_service, price_service
from app.services.compute import group
from app.services.thesis_service import list_thesis_performance

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def _cold_caches():
    for cache in (
        group._indicator_cache,
        price_service._indicator_cache,
        companion_pulse_service._pulse_cache,
        move_scale_service._move_scale_cache,
    ):
        cache.clear()


async def _book(db) -> tuple[Asset, list[PriceHistory]]:
    """One asset with enough daily bars that no read needs a backfill."""
    asset = Asset(symbol="AAPL", name="Apple", type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()
    days = [date.today() - timedelta(days=n) for n in range(900, -1, -1)]
    bars = [
        PriceHistory(asset_id=asset.id, date=d, open=c, high=c, low=c, close=c, volume=1)
        for d, c in ((d, 100.0 + i % 7) for i, d in enumerate(days))
    ]
    db.add_all(bars)
    await db.commit()
    return asset, bars


@contextmanager
def _sqlite_upsert(db):
    """Skip the PostgreSQL-only statement; the rest of the write runs for real."""
    with patch.object(db, "execute", AsyncMock()):
        yield


async def _correct_last_close(db, asset, bars, close: float):
    bar = bars[-1]
    bar.close = close
    row = {"open": close, "high": close, "low": close, "close": close, "volume": 1}
    with _sqlite_upsert(db):
        await PriceRepository(db).upsert_prices(AssetRef.of(asset), pd.DataFrame([row], index=[bar.date]))


@patch("app.services.compute.group.merge_fundamentals_from_cache")
async def test_a_corrected_close_reaches_the_group_snapshot(_fundamentals, db):
    asset, bars = await _book(db)
    before = await group.compute_indicators_for_symbols(db, ["AAPL"])

    await _correct_last_close(db, asset, bars, 500.0)
    after = await group.compute_indicators_for_symbols(db, ["AAPL"])

    assert after != before


@patch("app.services.price_service.merge_fundamentals_into_rows")
async def test_a_corrected_close_reaches_the_detail_indicators(_fundamentals, db):
    asset, bars = await _book(db)
    before = await price_service.get_indicators(db, asset, "AAPL", "3mo")

    await _correct_last_close(db, asset, bars, 500.0)
    after = await price_service.get_indicators(db, asset, "AAPL", "3mo")

    assert before[-1].close != after[-1].close == 500.0


async def test_a_corrected_close_reaches_the_thesis_curves(db):
    asset, bars = await _book(db)
    db.add(Thesis(name="T", opened_at=date.today() - timedelta(days=30), assets=[asset]))
    await db.commit()
    before = await list_thesis_performance(db)

    await _correct_last_close(db, asset, bars, 500.0)
    after = await list_thesis_performance(db)

    assert after[0]["points"][-1]["pct"] > before[0]["points"][-1]["pct"]


async def test_a_corrected_close_reaches_the_pulse(db):
    asset, bars = await _book(db)
    db.add(Thesis(name="T", opened_at=date.today(), assets=[asset]))
    await db.commit()
    await companion_pulse_service.build_pulse(db)

    await _correct_last_close(db, asset, bars, 500.0)
    after = await companion_pulse_service.build_pulse(db)

    assert after.symbols["AAPL"].closes[-1].close == 500.0


async def test_a_purge_moves_the_revision_and_an_empty_one_does_not(db):
    asset, bars = await _book(db)
    repo = PriceRepository(db)
    start = price_revisions([asset.id])

    await repo.delete_prices_after(asset.id, date.today())
    assert price_revisions([asset.id]) == start

    await repo.delete_prices_after(asset.id, date.today() - timedelta(days=1))
    assert price_revisions([asset.id]) != start


async def test_a_commit_that_fails_leaves_the_revision(db):
    asset, _ = await _book(db)
    start = price_revisions([asset.id])

    with patch.object(db, "commit", AsyncMock(side_effect=RuntimeError("lost"))), pytest.raises(RuntimeError):
        await PriceRepository(db).delete_prices_on(asset.id, [date.today()])

    assert price_revisions([asset.id]) == start
