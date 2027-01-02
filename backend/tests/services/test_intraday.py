"""Tests for intraday price fetching and session classification."""

from datetime import datetime, timedelta, timezone
from functools import partial
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import pytest
from yahooquery import Ticker

from app.domain import AssetRef
from app.repositories.intraday_repo import StoredBars
from app.services.intraday import (
    INTRADAY_UPSERT_CHUNK_ROWS,
    _changed_rows,
    _classify_session,
    fetch_and_store_intraday,
)
from app.services.yahoo import yahoo_client
from app.services.yahoo._intraday import ProviderIntradayBar
from tests.services.yahoo_fakes import RecordedSession, edited_chart

pytestmark = pytest.mark.asyncio(loop_scope="function")

ET = ZoneInfo("America/New_York")
CPH = ZoneInfo("Europe/Copenhagen")


# ---------- _classify_session ----------


class TestClassifySession:
    """Session classification: venue schedule first, wall-clock fallback."""

    async def test_us_premarket(self):
        ts = datetime(2026, 2, 25, 7, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "pre"

    async def test_us_regular(self):
        ts = datetime(2026, 2, 25, 10, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "regular"

    async def test_us_regular_at_open(self):
        ts = datetime(2026, 2, 25, 9, 30, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "regular"

    async def test_us_post_at_close(self):
        ts = datetime(2026, 2, 25, 16, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "post"

    async def test_us_postmarket(self):
        ts = datetime(2026, 2, 25, 18, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "post"

    async def test_us_half_day_post_after_early_close(self):
        """Day after Thanksgiving 2023: 13:00 ET close. 14:00 ET is post —
        the old wall-clock table filed it as regular."""
        ts = datetime(2023, 11, 24, 14, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("AAPL")) == "post"

    async def test_copenhagen_regular(self):
        """NKT.CO: 10:00 CET is inside XCSE regular hours."""
        ts = datetime(2026, 2, 25, 10, 0, tzinfo=CPH)
        assert _classify_session(ts, AssetRef("NKT.CO")) == "regular"

    async def test_copenhagen_morning_auction_files_as_pre(self):
        """XCSE has no extended hours; an 8:30 bar is a closed-phase print
        filed to the nearer boundary — the upcoming open."""
        ts = datetime(2026, 2, 25, 8, 30, tzinfo=CPH)
        assert _classify_session(ts, AssetRef("NKT.CO")) == "pre"

    async def test_copenhagen_evening_files_as_post(self):
        ts = datetime(2026, 2, 25, 17, 30, tzinfo=CPH)
        assert _classify_session(ts, AssetRef("NKT.CO")) == "post"

    async def test_unknown_venue_uses_tz_fallback(self):
        """No venue but a bar timezone: generic local hours beat assuming ET."""
        ts = datetime(2026, 2, 25, 10, 0, tzinfo=CPH)
        assert _classify_session(ts, AssetRef("FOO.XX"), "Europe/Copenhagen") == "regular"

    async def test_unknown_venue_and_tz_falls_back_to_et(self):
        """Nothing to go on: 10:00 CET reads as 4:00 ET → 'pre'. Documents the
        residual fallback limitation for fully unresolvable symbols."""
        ts = datetime(2026, 2, 25, 10, 0, tzinfo=CPH)
        assert _classify_session(ts, AssetRef("FOO.XX"), None) == "pre"

    async def test_unknown_venue_bad_tz_string_falls_back_to_et(self):
        ts = datetime(2026, 2, 25, 10, 0, tzinfo=ET)
        assert _classify_session(ts, AssetRef("FOO.XX"), "Unknown/Timezone") == "regular"

    async def test_london_regular(self):
        ts = datetime(2026, 2, 25, 12, 0, tzinfo=ZoneInfo("Europe/London"))
        assert _classify_session(ts, AssetRef("HSBA.L")) == "regular"

    async def test_london_before_open_files_as_pre(self):
        ts = datetime(2026, 2, 25, 7, 30, tzinfo=ZoneInfo("Europe/London"))
        assert _classify_session(ts, AssetRef("HSBA.L")) == "pre"


# ---------- YahooClient.intraday ----------
#
# The Yahoo fetch lives on the client now. It returns divisor-normalised
# bars carrying ``tz_name`` so the intraday module can classify sessions.


def _stamps(tz: ZoneInfo, *times: tuple[int, ...]) -> list[int]:
    return [int(datetime(2026, 2, 25, *t, tzinfo=tz).timestamp()) for t in times]


async def _intraday(symbols: list[str], replies: dict, session: RecordedSession | None = None) -> dict:
    session = session or RecordedSession(replies=replies)
    yahoo_client._invalidate_session()
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=session)):
        result = await yahoo_client.intraday(symbols)
    yahoo_client._invalidate_session()
    return result


class TestClientIntraday:
    async def test_bars_carry_the_timezone_of_the_chart(self):
        """Each bar carries tz_name so the caller can classify sessions later."""
        result = await _intraday(["NKT.CO"], {"NKT.CO": edited_chart(exchangeTimezoneName="Europe/Copenhagen")})

        assert {bar.tz_name for bar in result["NKT.CO"]} == {"Europe/Copenhagen"}

    async def test_asks_for_pre_and_post_market_bars(self):
        session = RecordedSession()

        await _intraday(["AAPL"], {}, session)

        assert session.requests[-1][1]["includePrePost"] == "true"

    async def test_empty_symbols_returns_empty(self):
        assert await yahoo_client.intraday([]) == {}

    async def test_pence_are_converted_to_pounds(self):
        reply = edited_chart(currency="GBp", closes=[8500.0])

        result = await _intraday(["VOD.L"], {"VOD.L": reply})

        assert result["VOD.L"][0].price == 85.0

    async def test_skips_subunit_venue_without_a_currency(self, caplog):
        """No currency for a pence-quoted listing means no derivable basis."""
        replies = {"VOD.L": edited_chart(currency=None)}

        result = await _intraday(["VOD.L", "AAPL"], replies)

        assert list(result) == ["AAPL"]
        assert "no currency for VOD.L" in caplog.text

    async def test_filters_synthetic_non_minute_boundary_bars(self):
        """Yahoo echo bars at non-minute-boundary timestamps are dropped."""
        berlin = ZoneInfo("Europe/Berlin")
        reply = edited_chart(
            currency="EUR",
            timestamps=_stamps(berlin, (10, 0), (10, 3, 43), (10, 5)),
            closes=[41.0, 41.75, 42.0],
        )

        result = await _intraday(["P911.DE"], {"P911.DE": reply})

        assert [bar.price for bar in result["P911.DE"]] == [41.0, 42.0]


# ---------- fetch_and_store_intraday ----------
#
# This integration adds session classification (which depends on
# per-exchange trading hours) on top of the client's raw bars.


def _bar(minute, price=30.0, volume=100, hour=9):
    return ProviderIntradayBar(
        timestamp=datetime(2026, 2, 25, hour, minute, tzinfo=ET),
        price=price,
        volume=volume,
        tz_name="America/New_York",
    )


def _stored(bars, session="pre"):
    """The StoredBars a refresh sees when ``bars`` are what the table holds."""
    newest = max(bars, key=lambda b: b.timestamp)
    return StoredBars(
        oldest=min(b.timestamp for b in bars),
        newest=newest.timestamp,
        newest_values=(newest.price, newest.volume, session),
    )


class TestChangedRows:
    """Only bars newer than, or moved at, the newest stored one get written."""

    async def test_identical_newest_row_is_dropped(self):
        rows = [
            {"timestamp": _bar(0).timestamp, "price": 30.0, "volume": 100, "session": "pre"},
        ]
        assert _changed_rows(rows, _stored([_bar(0)])) == []

    async def test_new_timestamp_is_kept(self):
        rows = [
            {"timestamp": _bar(1).timestamp, "price": 30.0, "volume": 100, "session": "pre"},
        ]
        assert len(_changed_rows(rows, _stored([_bar(0)]))) == 1

    async def test_moved_price_is_kept(self):
        rows = [
            {"timestamp": _bar(0).timestamp, "price": 31.0, "volume": 100, "session": "pre"},
        ]
        assert len(_changed_rows(rows, _stored([_bar(0)]))) == 1

    async def test_moved_volume_is_kept(self):
        rows = [
            {"timestamp": _bar(0).timestamp, "price": 30.0, "volume": 900, "session": "pre"},
        ]
        assert len(_changed_rows(rows, _stored([_bar(0)]))) == 1

    async def test_reclassified_session_is_kept(self):
        rows = [
            {"timestamp": _bar(0).timestamp, "price": 30.0, "volume": 100, "session": "regular"},
        ]
        assert len(_changed_rows(rows, _stored([_bar(0)]))) == 1

    async def test_bar_older_than_the_newest_stored_is_skipped_unread(self):
        """Settled: it is not compared with anything, even if it differs."""
        rows = [
            {"timestamp": _bar(0).timestamp, "price": 99.0, "volume": 1, "session": "pre"},
        ]
        assert _changed_rows(rows, _stored([_bar(0), _bar(1)])) == []

    async def test_asset_with_nothing_stored_keeps_every_row(self):
        rows = [{"timestamp": _bar(m).timestamp, "price": 30.0, "volume": 100, "session": "pre"} for m in range(3)]
        assert _changed_rows(rows, None) == rows

    async def test_stored_timestamp_in_another_zone_still_matches(self):
        """Storage hands back UTC; the fetch classifies in exchange-local time."""
        bar = _bar(0)
        stored = StoredBars(
            oldest=bar.timestamp.astimezone(timezone.utc),
            newest=bar.timestamp.astimezone(timezone.utc),
            newest_values=(30.0, 100, "pre"),
        )
        rows = [{"timestamp": bar.timestamp, "price": 30.0, "volume": 100, "session": "pre"}]
        assert _changed_rows(rows, stored) == []


class TestFetchAndStoreIntraday:
    """DB storage: stale-bar cleanup, no-op suppression, chunked upserts."""

    async def test_deletes_stale_bars_before_upsert(self):
        """Bars older than the oldest fresh bar should be deleted."""
        fresh_bars = [_bar(0, 30.0, 100), _bar(0, 31.0, 200, hour=10)]
        stale_ts = datetime(2026, 2, 24, 10, 0, tzinfo=ET)

        mock_db = AsyncMock()
        stored = {1: StoredBars(stale_ts, stale_ts, (1.0, 1, "regular"))}

        with (
            patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"KTOS": fresh_bars}),
            patch(
                "app.services.intraday.IntradayRepository.load_stored_edges",
                new_callable=AsyncMock,
                return_value=stored,
            ),
        ):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == 2

        calls = mock_db.execute.call_args_list
        assert len(calls) == 2
        assert "DELETE" in str(calls[0].args[0]).upper()
        assert "INSERT" in str(calls[1].args[0]).upper()

    async def test_no_stale_bars_issues_no_delete(self):
        """The delete is skipped when nothing stored predates the fetch."""
        fresh_bars = [_bar(0, 30.0, 100)]
        mock_db = AsyncMock()

        with (
            patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"KTOS": fresh_bars}),
            patch(
                "app.services.intraday.IntradayRepository.load_stored_edges", new_callable=AsyncMock, return_value={}
            ),
        ):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == 1
        calls = mock_db.execute.call_args_list
        assert len(calls) == 1
        assert "INSERT" in str(calls[0].args[0]).upper()

    async def test_unchanged_bars_write_nothing(self):
        """A poll that returns the same bars again must not touch the table."""
        fresh_bars = [_bar(0, 30.0, 100), _bar(1, 30.5, 120)]
        stored = {1: _stored(fresh_bars)}

        mock_db = AsyncMock()

        with (
            patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"KTOS": fresh_bars}),
            patch(
                "app.services.intraday.IntradayRepository.load_stored_edges",
                new_callable=AsyncMock,
                return_value=stored,
            ),
        ):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == 0
        mock_db.execute.assert_not_called()
        mock_db.commit.assert_awaited()

    async def test_only_the_moved_bar_is_written(self):
        """The steady state: one new bar per minute, not the whole day."""
        settled = [_bar(m, 30.0 + m, 100) for m in range(5)]
        stored = {1: _stored(settled)}
        fresh_bars = settled + [_bar(5, 35.0, 100)]

        mock_db = AsyncMock()

        with (
            patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"KTOS": fresh_bars}),
            patch(
                "app.services.intraday.IntradayRepository.load_stored_edges",
                new_callable=AsyncMock,
                return_value=stored,
            ),
        ):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == 1

    async def test_large_fetch_is_chunked(self):
        """A full session's bars are split across statements, not sent as one."""
        fresh_bars = [
            ProviderIntradayBar(
                timestamp=datetime(2026, 2, 25, 4, 0, tzinfo=ET) + timedelta(minutes=m),
                price=30.0,
                volume=100,
                tz_name="America/New_York",
            )
            for m in range(INTRADAY_UPSERT_CHUNK_ROWS * 2 + 10)
        ]

        mock_db = AsyncMock()

        with (
            patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"KTOS": fresh_bars}),
            patch(
                "app.services.intraday.IntradayRepository.load_stored_edges", new_callable=AsyncMock, return_value={}
            ),
        ):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == len(fresh_bars)
        assert mock_db.execute.await_count == 3

    async def test_no_data_returns_zero(self):
        mock_db = AsyncMock()

        with patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={}):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("KTOS", 1)])

        assert count == 0
        mock_db.execute.assert_not_called()

    async def test_skips_refs_without_stored_id(self):
        """Bars for refs not bound to a stored asset row are skipped."""
        mock_db = AsyncMock()

        with patch.object(yahoo_client, "intraday", new_callable=AsyncMock, return_value={"UNKNOWN": [_bar(0)]}):
            count = await fetch_and_store_intraday(mock_db, [AssetRef("UNKNOWN")])

        assert count == 0
        mock_db.execute.assert_not_called()
