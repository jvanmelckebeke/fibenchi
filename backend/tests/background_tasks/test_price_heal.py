"""Tests for the price self-heal service.

``heal_unreconciled_prices`` refreshes grouped assets whose latest stored bar is
older than the session before the live quote, or whose close reconciles with
neither that quote's price nor its previous close — the conditions under which
the frontend blanks σ-Move.
"""

from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest
from sqlalchemy import delete, update

from app.background_tasks import price_heal
from app.background_tasks.price_heal import MAX_HEALS_PER_RUN, heal_unreconciled_prices
from app.domain import AssetRef
from app.domain.session_quote import SessionQuote
from app.models import PriceHistory
from app.repositories.price_repo import PriceRepository
from app.schemas.quote import Quote
from tests.helpers import seed_asset_with_prices

pytestmark = pytest.mark.asyncio(loop_scope="function")


@pytest.fixture(autouse=True)
def _reset_cooldowns():
    price_heal._last_attempt.clear()
    yield
    price_heal._last_attempt.clear()


def _provider_with_quotes(quotes):
    provider = MagicMock()
    provider.batch_fetch_quotes = AsyncMock(return_value=quotes)
    return provider


def _quote(symbol, price, prev, state="REGULAR"):
    return Quote(symbol=symbol, price=price, previous_close=prev, market_state=state)


async def _latest_close(db, asset) -> float:
    latest = await PriceRepository(db).get_latest_closes([asset.id])
    return latest[asset.id][1]


async def test_heal_refreshes_unreconciled_asset(db):
    """A stored close matching neither price nor previous_close gets refreshed."""
    asset = await seed_asset_with_prices(db, "PRY.MI", n_days=30)
    close = await _latest_close(db, asset)

    # Quote two sessions ahead of the stored bar: nothing reconciles.
    provider = _provider_with_quotes([_quote("PRY.MI", close * 0.90, close * 0.95)])
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch(
            "app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=22
        ) as mock_sync,
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {"PRY.MI": 22}
    # The heal hands the quote it already fetched to the sync.
    mock_sync.assert_awaited_once_with(
        db,
        AssetRef.of(asset),
        period="1mo",
        quote=SessionQuote(close * 0.90, close * 0.95, "REGULAR", None),
    )


async def test_heal_failure_is_non_fatal_and_rolls_back(db):
    """A heal that raises doesn't abort the others, and its half-applied
    transaction is rolled back so the shared session stays usable for the
    remaining symbols."""
    good = await seed_asset_with_prices(db, "GOOD.OL", n_days=30)
    bad = await seed_asset_with_prices(db, "BAD.OL", n_days=30)
    good_close = await _latest_close(db, good)
    bad_close = await _latest_close(db, bad)

    # Both quotes sit two sessions ahead of the stored bar: nothing reconciles,
    # so both are due for a heal.
    provider = _provider_with_quotes(
        [
            _quote("GOOD.OL", good_close * 0.90, good_close * 0.95),
            _quote("BAD.OL", bad_close * 0.90, bad_close * 0.95),
        ]
    )

    async def fake_sync(_db, asset, **_kw):
        if asset.symbol == "BAD.OL":
            raise RuntimeError("boom")
        return 22

    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", side_effect=fake_sync),
        patch.object(db, "rollback", new_callable=AsyncMock) as mock_rollback,
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {"GOOD.OL": 22}
    assert "BAD.OL" not in healed
    mock_rollback.assert_awaited_once()


async def test_heal_skips_reconciling_assets(db):
    """Assets whose stored bar matches price or previous_close are left alone."""
    a1 = await seed_asset_with_prices(db, "PREV", n_days=30)
    a2 = await seed_asset_with_prices(db, "CURR", n_days=30)
    c1 = await _latest_close(db, a1)
    c2 = await _latest_close(db, a2)

    provider = _provider_with_quotes(
        [
            # Normal market-hours state: stored bar is the quote's prior session.
            _quote("PREV", c1 * 0.95, c1),
            # Current session already stored (settled close equals the price).
            _quote("CURR", c2, c2 * 1.05),
        ]
    )
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock) as mock_sync,
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {}
    mock_sync.assert_not_awaited()


async def test_heal_skips_assets_without_stored_bars(db):
    """No stored bars → initial fill is the sync's job, not the heal loop's."""
    await seed_asset_with_prices(db, "NEWB", n_days=0)

    provider = _provider_with_quotes([_quote("NEWB", 100.0, 99.0)])
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock) as mock_sync,
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {}
    mock_sync.assert_not_awaited()


async def test_heal_skips_dead_quotes(db):
    """A quote with neither price nor previous_close can't anchor a comparison."""
    await seed_asset_with_prices(db, "DEAD", n_days=30)

    provider = _provider_with_quotes([_quote("DEAD", None, None)])
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock) as mock_sync,
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {}
    mock_sync.assert_not_awaited()


async def test_heal_cooldown_prevents_hammering(db):
    """A symbol healed once is not re-attempted within the cooldown window."""
    seed = await seed_asset_with_prices(db, "LAG.MI", n_days=30)
    close = await _latest_close(db, seed)

    # Still unreconcilable after the heal (Yahoo keeps serving lagged data).
    provider = _provider_with_quotes([_quote("LAG.MI", close * 0.90, close * 0.95)])
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=0) as mock_sync,
    ):
        await heal_unreconciled_prices(db)
        await heal_unreconciled_prices(db)

    mock_sync.assert_awaited_once()


async def test_heal_success_does_not_burn_the_cooldown(db):
    """The 30-minute lockout exists for "Yahoo is serving unreconcilable data".
    A heal that actually repaired the symbol must not buy it: before #627 the
    cooldown was charged on the *attempt*, so a heal that structurally could
    not work (the orphan purge never fired) locked the symbol out every run
    while changing nothing."""
    asset = await seed_asset_with_prices(db, "FIXD.MI", n_days=30)
    close = await _latest_close(db, asset)
    fixed_price = close * 0.90
    provider = _provider_with_quotes([_quote("FIXD.MI", fixed_price, close * 0.95)])

    async def repairing_sync(session, ref, period=None, quote=None):
        """Stand in for a sync that genuinely fixes the stored bar."""
        latest = await PriceRepository(session).get_latest_closes([ref.id])
        await session.execute(
            update(PriceHistory)
            .where(PriceHistory.asset_id == ref.id, PriceHistory.date == latest[ref.id][0])
            .values(close=fixed_price)
        )
        await session.commit()
        return 1

    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", side_effect=repairing_sync),
    ):
        await heal_unreconciled_prices(db)

    assert await _latest_close(db, asset) == pytest.approx(fixed_price)
    assert "FIXD.MI" not in price_heal._last_attempt


async def test_heal_error_still_sets_the_cooldown(db):
    """A symbol whose refresh raises must still back off, or a persistently
    failing symbol is retried every run."""
    asset = await seed_asset_with_prices(db, "BOOM.MI", n_days=30)
    close = await _latest_close(db, asset)
    provider = _provider_with_quotes([_quote("BOOM.MI", close * 0.90, close * 0.95)])

    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch(
            "app.background_tasks.price_heal.sync_asset_prices",
            new_callable=AsyncMock,
            side_effect=RuntimeError("yahoo down"),
        ),
    ):
        healed = await heal_unreconciled_prices(db)

    assert healed == {}
    assert "BOOM.MI" in price_heal._last_attempt


async def test_heal_caps_per_run_and_defers_rest(db):
    """At most MAX_HEALS_PER_RUN symbols are refreshed per run; the rest follow."""
    n = MAX_HEALS_PER_RUN + 2
    assets = [await seed_asset_with_prices(db, f"S{i:02d}", n_days=10) for i in range(n)]
    closes = {a.symbol: await _latest_close(db, a) for a in assets}

    provider = _provider_with_quotes([_quote(s, c * 0.90, c * 0.95) for s, c in closes.items()])
    with (
        patch("app.services.price_sync.get_price_provider", return_value=provider),
        patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=1) as mock_sync,
    ):
        first = await heal_unreconciled_prices(db)
        second = await heal_unreconciled_prices(db)

    assert len(first) == MAX_HEALS_PER_RUN
    assert len(second) == 2  # deferred symbols healed next run, not lost
    assert mock_sync.await_count == n


class TestDateBasedStaleness:
    """The date test catches what the price test structurally cannot.

    A close comparison measures how far the price moved, not which session the
    bar is. Across a missing stretch the market barely moved, so the stored bar
    sits inside tolerance of the live quote's previous close and the heal
    declines — precisely when it is needed.
    """

    @staticmethod
    def _sessions(symbol: str = "PRY.MI") -> list[date]:
        """The venue's recent sessions, newest first. Derived rather than
        hardcoded so the test doesn't expire."""
        venue = AssetRef(symbol).venue
        assert venue is not None
        sessions = venue.recent_sessions(date.today(), 6)
        assert sessions and len(sessions) >= 4
        return sessions

    @staticmethod
    async def _stored_at(db, asset, bar_date: date, close: float) -> None:
        """Make ``bar_date`` the asset's latest stored bar."""
        await db.execute(delete(PriceHistory).where(PriceHistory.asset_id == asset.id))
        for day in (bar_date - timedelta(days=7), bar_date):
            db.add(
                PriceHistory(
                    asset_id=asset.id,
                    date=day,
                    open=close,
                    high=close,
                    low=close,
                    close=close,
                    volume=1000,
                )
            )
        await db.flush()

    async def test_heals_a_stale_bar_a_flat_market_hides(self, db):
        sessions = self._sessions()
        asset = await seed_asset_with_prices(db, "PRY.MI", n_days=30)
        await self._stored_at(db, asset, sessions[3], 122.20)

        # 0.2% from the quote's previous close — well inside SESSION_MATCH_TOL,
        # so the price test alone reads this three-session-old bar as current.
        quote = _quote("PRY.MI", 124.60, 122.45)
        quote.session_date = sessions[0].isoformat()

        with (
            patch("app.services.price_sync.get_price_provider", return_value=_provider_with_quotes([quote])),
            patch(
                "app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=3
            ) as mock_sync,
        ):
            healed = await heal_unreconciled_prices(db)

        assert healed == {"PRY.MI": 3}
        mock_sync.assert_awaited_once()

    async def test_leaves_the_prior_session_bar_alone(self, db):
        """The ordinary mid-session state: the stored bar is the session before
        the quote's. Healing it every 10 minutes would be the opposite bug."""
        sessions = self._sessions("NEX.PA")
        asset = await seed_asset_with_prices(db, "NEX.PA", n_days=30)
        await self._stored_at(db, asset, sessions[1], 136.60)

        quote = _quote("NEX.PA", 140.10, 136.80)
        quote.session_date = sessions[0].isoformat()

        with (
            patch("app.services.price_sync.get_price_provider", return_value=_provider_with_quotes([quote])),
            patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock) as mock_sync,
        ):
            assert await heal_unreconciled_prices(db) == {}
        mock_sync.assert_not_awaited()

    async def test_still_catches_a_wrong_close_on_a_correctly_dated_bar(self, db):
        """A partial close persisted mid-session: the date is right and only
        the price test can tell."""
        sessions = self._sessions()
        asset = await seed_asset_with_prices(db, "PRY.MI", n_days=30)
        await self._stored_at(db, asset, sessions[1], 100.00)

        quote = _quote("PRY.MI", 124.60, 122.45)
        quote.session_date = sessions[0].isoformat()

        with (
            patch("app.services.price_sync.get_price_provider", return_value=_provider_with_quotes([quote])),
            patch(
                "app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=1
            ) as mock_sync,
        ):
            assert await heal_unreconciled_prices(db) == {"PRY.MI": 1}
        mock_sync.assert_awaited_once()

    async def test_without_a_session_date_the_price_test_is_in_sole_charge(self, db):
        """Fail-safe: a degraded quote must not start healing everything."""
        sessions = self._sessions()
        asset = await seed_asset_with_prices(db, "PRY.MI", n_days=30)
        await self._stored_at(db, asset, sessions[3], 122.20)

        with (
            patch(
                "app.services.price_sync.get_price_provider",
                return_value=_provider_with_quotes([_quote("PRY.MI", 124.60, 122.45)]),
            ),
            patch("app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock) as mock_sync,
        ):
            assert await heal_unreconciled_prices(db) == {}
        mock_sync.assert_not_awaited()

    async def test_a_date_stale_symbol_yahoo_cannot_fix_backs_off(self, db):
        """The cooldown must be charged on the same predicate the detection
        uses, or a symbol whose stale bar keeps reconciling on price is retried
        every run forever."""
        sessions = self._sessions()
        asset = await seed_asset_with_prices(db, "PRY.MI", n_days=30)
        await self._stored_at(db, asset, sessions[3], 122.20)

        quote = _quote("PRY.MI", 124.60, 122.45)
        quote.session_date = sessions[0].isoformat()

        with (
            patch("app.services.price_sync.get_price_provider", return_value=_provider_with_quotes([quote])),
            patch(
                "app.background_tasks.price_heal.sync_asset_prices", new_callable=AsyncMock, return_value=0
            ) as mock_sync,
        ):
            await heal_unreconciled_prices(db)
            await heal_unreconciled_prices(db)

        mock_sync.assert_awaited_once()
        assert "PRY.MI" in price_heal._last_attempt


class TestBarsTheRuleCannotJudge:
    """Nothing says such a bar is wrong, so the heal only refetches it."""

    @staticmethod
    async def _run(db, symbol: str, bar_date: date, close: float, quote: Quote):
        """Heal an asset whose only bar is ``bar_date`` with a Yahoo that no
        longer sends that day. Returns the history fetch and the stored bar."""
        asset = await seed_asset_with_prices(db, symbol, n_days=0)
        db.add(PriceHistory(asset_id=asset.id, date=bar_date, open=close, high=close, low=close, close=close, volume=0))
        await db.commit()
        provider = _provider_with_quotes([quote])
        provider.fetch_history = AsyncMock(return_value=pd.DataFrame())
        with patch("app.services.price_sync.get_price_provider", return_value=provider):
            await heal_unreconciled_prices(db)
            await heal_unreconciled_prices(db)
        latest = await PriceRepository(db).get_latest_closes([asset.id])
        return provider.fetch_history, latest[asset.id]

    async def test_a_real_session_after_the_quotes_stays(self, db):
        newest, prior = AssetRef("PRY.MI").venue.recent_sessions(date.today(), 2)
        quote = _quote("PRY.MI", 124.60, 122.45, state="CLOSED")
        quote.session_date = prior.isoformat()

        fetch, stored = await self._run(db, "PRY.MI", newest, 130.0, quote)

        fetch.assert_awaited_once()  # the second run is on cooldown
        assert stored == (newest, 130.0)

    async def test_a_venue_without_a_calendar_is_compared_by_price(self, db):
        today = date.today()
        quote = _quote("EURUSD=X", 1.10, 1.09)
        quote.session_date = today.isoformat()

        fetch, stored = await self._run(db, "EURUSD=X", today - timedelta(days=3), 1.20, quote)

        fetch.assert_awaited_once()
        assert stored == (today - timedelta(days=3), 1.20)

    async def test_a_close_matching_the_previous_close_is_left_alone(self, db):
        today = date.today()
        quote = _quote("EURUSD=X", 1.10, 1.09)
        quote.session_date = today.isoformat()

        fetch, _ = await self._run(db, "EURUSD=X", today - timedelta(days=3), 1.09, quote)

        fetch.assert_not_awaited()


# ---------------------------------------------------------------------------
# Interior-hole heal (issue #559 fix 3)
# ---------------------------------------------------------------------------

from app.background_tasks.price_heal import find_interior_holes, heal_interior_holes  # noqa: E402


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
