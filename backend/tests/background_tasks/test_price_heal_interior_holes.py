"""Tests for the interior-hole heal: sessions missing from the middle of a stored series."""

from datetime import date, timedelta
from unittest.mock import AsyncMock, patch

import pytest
from sqlalchemy import delete

from app.background_tasks import price_heal
from app.background_tasks.price_heal import find_interior_holes, heal_interior_holes
from app.domain import AssetRef
from app.models import PriceHistory
from app.repositories.price_repo import PriceRepository
from tests.helpers import seed_asset_with_prices

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def _reset_hole_state():
    price_heal._hole_attempts.clear()
    price_heal._last_hole_scan = None
    price_heal._hole_backlog = False
    yield
    price_heal._hole_attempts.clear()
    price_heal._last_hole_scan = None
    price_heal._hole_backlog = False


def test_find_interior_holes_strictly_inside():
    """Only mid-series misses count — leading/trailing gaps are other jobs'."""
    d = date(2026, 8, 3)
    stored = {d, d + timedelta(days=2), d + timedelta(days=4)}
    sessions = {d + timedelta(days=i) for i in range(-2, 7)}
    holes = find_interior_holes(stored, sessions)
    assert holes == {d + timedelta(days=1), d + timedelta(days=3)}


def test_find_interior_holes_empty_inputs():
    assert find_interior_holes(set(), {date(2026, 8, 3)}) == set()
    assert find_interior_holes({date(2026, 8, 3)}, set()) == set()


async def _seed_with_hole(db, symbol="AAPL", frac=0.5):
    """Seed a US asset and delete one real interior session's bar.

    ``frac`` places the hole within the stored range (0 = oldest end,
    1 = newest end); always strictly interior.
    """
    asset = await seed_asset_with_prices(db, symbol, n_days=60)
    stored = {p.date for p in await PriceRepository(db).list_by_asset(asset.id)}
    sessions = sorted(AssetRef(symbol).venue.session_dates(min(stored), max(stored)))
    hole = sessions[max(1, min(len(sessions) - 2, int(len(sessions) * frac)))]
    await db.execute(
        delete(PriceHistory).where(
            PriceHistory.asset_id == asset.id,
            PriceHistory.date == hole,
        )
    )
    await db.commit()
    return asset, hole


async def test_hole_heal_detects_and_refetches(db):
    """A deleted mid-series session is detected and re-fetched: the range ends
    on the hole and starts early enough to hold bars Yahoo does have."""
    asset, hole = await _seed_with_hole(db)
    with patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync:
        sync.return_value = 1
        healed = await heal_interior_holes(db, force=True)
    assert healed == {asset.symbol: 1}
    sync.assert_awaited_once()
    _, called_asset, start, last = sync.await_args.args
    assert called_asset.id == asset.id
    assert start == hole - timedelta(days=5)
    assert last == hole


async def test_hole_heal_clean_series_no_fetch(db):
    """Seeded weekday bars (holidays included as extra rows) yield no holes —
    an exchange holiday must never be treated as missing data."""
    await seed_asset_with_prices(db, "AAPL", n_days=60)
    with patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync:
        healed = await heal_interior_holes(db, force=True)
    assert healed == {}
    sync.assert_not_awaited()


async def test_hole_heal_cooldown_same_holes(db):
    """The same unfilled hole set is not re-fetched within the retry cooldown."""
    await _seed_with_hole(db)
    with patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync:
        sync.return_value = 0
        first = await heal_interior_holes(db, force=True)
        second = await heal_interior_holes(db, force=True)
    assert first and second == {}
    sync.assert_awaited_once()


async def test_hole_heal_scan_interval_throttles(db):
    """Without force, a scan only runs once per HOLE_SCAN_INTERVAL_SECONDS."""
    await _seed_with_hole(db)
    with patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync:
        sync.return_value = 1
        first = await heal_interior_holes(db)
        second = await heal_interior_holes(db)
    assert first != {} and second == {}
    sync.assert_awaited_once()


async def test_hole_heal_failure_does_not_abort_batch(db):
    """One symbol's failed re-fetch must not kill the rest of the scan.

    Staging regression (2026-08-05): AIFS.DE raised "No data found", the
    rollback in the except path expired every ORM instance in the session,
    and the next candidate's attribute access crashed the whole job with
    MissingGreenlet — remaining candidates were never attempted.
    """
    await _seed_with_hole(db, "AAAA")
    await _seed_with_hole(db, "BBBB")

    async def sync_side_effect(db_, asset, start, last):
        if asset.symbol == "AAAA":
            raise ValueError("No data found for AAAA")
        return 1

    with patch.object(price_heal, "sync_asset_prices_range", new=AsyncMock(side_effect=sync_side_effect)) as sync:
        healed = await heal_interior_holes(db, force=True)

    assert sync.await_count == 2
    assert "AAAA" not in healed
    assert healed.get("BBBB") == 1
    # The failed symbol still lands on cooldown so it isn't retried every scan.
    assert "AAAA" in price_heal._hole_attempts


async def test_hole_heal_prioritizes_newest_holes(db):
    """When the per-scan cap forces a choice, the symbol whose hole is most
    recent goes first — a hole at yesterday's session blanks σ-Move *today*,
    an old interior hole only dents historical charts."""
    await _seed_with_hole(db, "OLDH", frac=0.2)
    await _seed_with_hole(db, "NEWH", frac=0.8)
    with (
        patch.object(price_heal, "MAX_HOLE_HEALS_PER_SCAN", 1),
        patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync,
    ):
        sync.return_value = 1
        healed = await heal_interior_holes(db, force=True)
    assert list(healed) == ["NEWH"]
    assert price_heal._hole_backlog is True


async def test_hole_heal_backlog_rescans_sooner(db):
    """A capped scan leaves unattempted symbols; the next scan then runs after
    the short backlog interval instead of the full one, and the backlog flag
    clears once nothing is deferred (2026-08-05: a feed-wide NaN session hit
    dozens of symbols at once — at the old fixed 6h cadence the tail waited
    days)."""
    await _seed_with_hole(db, "AAAA")
    await _seed_with_hole(db, "BBBB")
    with (
        patch.object(price_heal, "MAX_HOLE_HEALS_PER_SCAN", 1),
        patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync,
    ):
        sync.return_value = 1
        first = await heal_interior_holes(db)
        assert len(first) == 1
        assert price_heal._hole_backlog is True

        # Immediately after: still throttled, even in backlog mode.
        assert await heal_interior_holes(db) == {}

        # Past the backlog interval (but far inside the normal 6h one): the
        # deferred symbol is attempted. The first symbol sits on the retry
        # cooldown (its mocked "heal" filled nothing), so it doesn't recount.
        price_heal._last_hole_scan -= price_heal.HOLE_BACKLOG_RESCAN_SECONDS + 1
        second = await heal_interior_holes(db)
        assert len(second) == 1
        assert set(first) != set(second)
        assert price_heal._hole_backlog is False


async def test_hole_heal_skips_unknown_venue(db):
    """No venue calendar → holes and holidays are indistinguishable → skip."""
    asset = await seed_asset_with_prices(db, "FOO.XX", n_days=60)
    stored = sorted({p.date for p in await PriceRepository(db).list_by_asset(asset.id)})
    await db.execute(
        delete(PriceHistory).where(
            PriceHistory.asset_id == asset.id,
            PriceHistory.date == stored[len(stored) // 2],
        )
    )
    await db.commit()
    with patch.object(price_heal, "sync_asset_prices_range", new_callable=AsyncMock) as sync:
        healed = await heal_interior_holes(db, force=True)
    assert healed == {}
    sync.assert_not_awaited()
