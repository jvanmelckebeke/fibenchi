"""When a stored bar goes: only when the quote or the venue's calendar says so.

``^HSI`` and ``AAPL`` have a trading calendar, ``^TWII`` has none. Sessions are
derived from the calendar so the tests don't expire.
"""

import logging
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import pandas as pd
import pytest

from app.background_tasks import price_heal
from app.domain import AssetRef
from app.domain.session_quote import SessionQuote
from app.models import Asset, AssetType, PriceHistory
from app.repositories.price_repo import PriceRepository, price_revisions
from app.schemas.quote import Quote
from app.services.price_store import store_frame
from tests.helpers import seed_asset_with_prices

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _sessions(symbol: str) -> list[date]:
    """The venue's recent sessions up to its local date, newest first. Weekdays
    for a symbol without a calendar."""
    venue = AssetRef(symbol).venue
    if venue is None:
        return [date.today() - timedelta(days=n) for n in range(6)]
    return venue.recent_sessions(venue.local_date(), 6)


def _non_session() -> date:
    """The latest past date AAPL's venue has no session on."""
    venue = AssetRef("AAPL").venue
    day = venue.local_date() - timedelta(days=1)
    while venue.is_session(day):
        day -= timedelta(days=1)
    return day


async def _stored(db, symbol: str, bars: dict[date, float]) -> AssetRef:
    asset = Asset(symbol=symbol, name=symbol, type=AssetType.STOCK, currency="USD")
    db.add(asset)
    await db.flush()
    for day, close in bars.items():
        db.add(PriceHistory(asset_id=asset.id, date=day, open=close, high=close, low=close, close=close, volume=0))
    await db.commit()
    return AssetRef.of(asset)


def _frame(bars: dict[date, float | None]) -> pd.DataFrame:
    closes = [float("nan") if c is None else c for c in bars.values()]
    data = {"open": closes, "high": closes, "low": closes, "close": closes, "volume": [1000] * len(closes)}
    return pd.DataFrame(data, index=list(bars))


async def _dates(db, ref) -> set[date]:
    return {p.date for p in await PriceRepository(db).list_by_asset(ref.id)}


@pytest.mark.parametrize("symbol", ["^TWII", "^HSI"])
async def test_a_quote_that_goes_back_a_session_keeps_the_later_bar(db, symbol):
    newest, prior, older = _sessions(symbol)[:3]
    ref = await _stored(db, symbol, {older: 38000.0, prior: 38774.4, newest: 39075.91})
    quote = SessionQuote(38774.4, 38000.0, "CLOSED", prior)

    await store_frame(db, ref, _frame({older: 38000.0, prior: 38774.4, newest: 39075.91}), quote)

    assert newest in await _dates(db, ref)


@pytest.mark.parametrize("state", ["REGULAR", "PRE", "CLOSED"])
@pytest.mark.parametrize("frame_ends", ["skips yesterday", "two sessions ago"])
async def test_the_session_before_stays_when_the_frame_leaves_it_out(db, state, frame_ends):
    today, yesterday, two_ago, three_ago = _sessions("AAPL")[:4]
    ref = await _stored(db, "AAPL", {yesterday: 100.0})
    frame = {three_ago: 98.0, two_ago: 99.0}
    if frame_ends == "skips yesterday":
        frame[today] = 101.0

    await store_frame(db, ref, _frame(frame), SessionQuote(101.0, 100.0, state, today))

    assert yesterday in await _dates(db, ref)


@pytest.mark.parametrize("todays_row", ["null close", "left out"])
async def test_a_settled_bar_of_today_stays_when_the_frame_has_no_price_for_it(db, todays_row):
    today, yesterday, two_ago = _sessions("AAPL")[:3]
    ref = await _stored(db, "AAPL", {today: 101.0})
    frame = {two_ago: 99.0, yesterday: 100.0}
    if todays_row == "null close":
        frame[today] = None

    await store_frame(db, ref, _frame(frame), SessionQuote(101.0, 100.0, "POSTPOST", today))

    assert today in await _dates(db, ref)


@pytest.mark.parametrize(
    ("state", "stored_close", "todays_row"),
    [
        ("CLOSED", 99.0, "null close"),  # 2% off the live price
        ("CLOSED", 99.0, "left out"),
        ("REGULAR", 101.0, "null close"),  # a forming bar is never stored
    ],
)
async def test_a_bar_of_the_quotes_session_goes_when_contradicted(db, state, stored_close, todays_row):
    today, yesterday, two_ago = _sessions("AAPL")[:3]
    ref = await _stored(db, "AAPL", {today: stored_close})
    frame = {two_ago: 99.0, yesterday: 100.0}
    if todays_row == "null close":
        frame[today] = None

    await store_frame(db, ref, _frame(frame), SessionQuote(101.0, 100.0, state, today))

    assert today not in await _dates(db, ref)


async def test_the_session_before_goes_when_its_close_is_off_the_previous_close(db):
    today, yesterday, two_ago, three_ago = _sessions("AAPL")[:4]
    ref = await _stored(db, "AAPL", {yesterday: 90.0})

    await store_frame(db, ref, _frame({three_ago: 98.0, two_ago: 99.0}), SessionQuote(101.0, 100.0, "CLOSED", today))

    assert yesterday not in await _dates(db, ref)


async def test_a_bar_later_than_the_venues_date_goes(db):
    today, yesterday = _sessions("AAPL")[:2]
    future = AssetRef("AAPL").venue.local_date() + timedelta(days=1)
    ref = await _stored(db, "AAPL", {future: 100.0})

    await store_frame(db, ref, _frame({yesterday: 100.0}), SessionQuote(101.0, 100.0, "CLOSED", today))

    assert future not in await _dates(db, ref)


async def test_a_bar_on_a_day_without_a_session_goes(db):
    closed_day = _non_session()
    session = AssetRef("AAPL").venue.previous_session(closed_day)
    ref = await _stored(db, "AAPL", {closed_day: 100.0})

    await store_frame(db, ref, _frame({session: 100.0}), SessionQuote(100.0, 99.0, "CLOSED", session))

    assert closed_day not in await _dates(db, ref)


@pytest.mark.parametrize("quote", [None, SessionQuote(101.0, 100.0, "REGULAR", None)])
async def test_nothing_goes_without_a_quote_or_a_session_date(db, quote):
    today, yesterday, two_ago = _sessions("AAPL")[:3]
    future = today + timedelta(days=30)
    ref = await _stored(db, "AAPL", {yesterday: 1.0, today: 1.0, future: 1.0})

    await store_frame(db, ref, _frame({two_ago: 99.0}), quote)

    assert await _dates(db, ref) == {two_ago, yesterday, today, future}


@pytest.mark.parametrize(
    "quote_numbers",
    [(None, 100.0), (float("nan"), 100.0), (101.0, None), (101.0, 0.0)],
)
async def test_a_missing_number_deletes_nothing_on_its_row(db, quote_numbers):
    today, yesterday, two_ago = _sessions("AAPL")[:3]
    price, previous_close = quote_numbers
    # Each bar is off the number its row compares with, so only a usable number may delete it.
    ref = await _stored(db, "AAPL", {yesterday: 1.0, today: 1.0})

    await store_frame(db, ref, _frame({two_ago: 99.0}), SessionQuote(price, previous_close, "CLOSED", today))

    price_usable = price == 101.0
    assert (today in await _dates(db, ref)) is not price_usable
    assert (yesterday in await _dates(db, ref)) is price_usable


async def test_nothing_goes_when_the_frame_writes_nothing(db):
    today = _sessions("AAPL")[0]
    ref = await _stored(db, "AAPL", {today: 1.0})

    await store_frame(db, ref, pd.DataFrame(), SessionQuote(101.0, 100.0, "CLOSED", today))

    assert await _dates(db, ref) == {today}


async def test_a_delete_moves_the_revision_and_is_logged(db, caplog):
    today, yesterday = _sessions("AAPL")[:2]
    ref = await _stored(db, "AAPL", {today: 90.0})
    before = price_revisions([ref.id])

    with caplog.at_level(logging.INFO, logger="app.services.price_store"):
        await store_frame(db, ref, _frame({yesterday: 100.0}), SessionQuote(101.0, 100.0, "CLOSED", today))

    assert price_revisions([ref.id]) != before
    for part in (today.isoformat(), "close 90", "price 101.0", "previous_close 100.0"):
        assert part in caplog.text


async def test_the_price_heal_removes_a_contradicted_bar_yahoo_no_longer_sends(db):
    today, yesterday = _sessions("AAPL")[:2]
    asset = await seed_asset_with_prices(db, "AAPL", n_days=0)
    ref = AssetRef.of(asset)
    db.add(PriceHistory(asset_id=ref.id, date=today, open=90, high=90, low=90, close=90.0, volume=0))
    await db.commit()
    provider = MagicMock()
    provider.batch_fetch_quotes = AsyncMock(
        return_value=[
            Quote(
                symbol="AAPL",
                price=101.0,
                previous_close=100.0,
                market_state="CLOSED",
                session_date=today.isoformat(),
            )
        ]
    )
    provider.fetch_history = AsyncMock(return_value=_frame({yesterday: 100.0}))
    price_heal._last_attempt.clear()

    with patch("app.services.price_sync.get_price_provider", return_value=provider):
        await price_heal.heal_unreconciled_prices(db)

    assert await _dates(db, ref) == {yesterday}
