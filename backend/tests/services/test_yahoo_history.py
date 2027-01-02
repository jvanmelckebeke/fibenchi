"""Tests for Yahoo Finance OHLCV history fetching."""

from contextlib import contextmanager
from datetime import date
from functools import partial
from unittest.mock import patch

import pytest
from curl_cffi import CurlECode
from curl_cffi.requests.exceptions import code2error
from yahooquery import Ticker

from app.services.yahoo import yahoo_client
from app.services.yahoo._parsers import PERIOD_MAP
from tests.services.yahoo_fakes import RecordedSession, edited_chart, recorded

pytestmark = pytest.mark.asyncio(loop_scope="function")


# The five sessions of the recorded charts.
SESSIONS = [date(2026, 12, d) for d in (18, 21, 22, 23, 24)]


@contextmanager
def _yahoo(session: RecordedSession):
    yahoo_client._invalidate_session()
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=session)):
        yield
    yahoo_client._invalidate_session()


def _chart_requests(session: RecordedSession, symbol: str) -> int:
    return sum(url.endswith(f"/chart/{symbol}") for url, _ in session.requests)


class TestFetchHistory:
    async def test_returns_the_bars_of_one_symbol_by_date(self):
        with _yahoo(RecordedSession()):
            df = await yahoo_client.history("AAPL", period="5d")

        assert list(df.index) == SESSIONS
        assert df["close"].iloc[-1] == pytest.approx(345.67, abs=0.01)
        assert "symbol" not in df.columns

    async def test_start_and_last_day_are_both_included(self):
        with _yahoo(RecordedSession()):
            df = await yahoo_client.history("AAPL", start=SESSIONS[1], last=SESSIONS[3])

        assert list(df.index) == SESSIONS[1:4]

    async def test_period_max_asks_for_everything(self):
        session = RecordedSession()
        with _yahoo(session):
            await yahoo_client.history("AAPL", period="max")

        params = session.requests[-1][1]
        assert "range" not in params
        assert int(params["period1"]) < 0

    async def test_period_alias_is_translated(self):
        session = RecordedSession()
        with _yahoo(session):
            await yahoo_client.history("AAPL", period="1w")

        assert session.requests[-1][1]["range"] == "5d"

    @pytest.mark.parametrize("reply", [recorded("chart_unknown"), ValueError("not JSON")])
    async def test_symbol_without_data_raises(self, reply):
        with _yahoo(RecordedSession(replies={"AAPL": reply})):
            with pytest.raises(ValueError, match="No data found"):
                await yahoo_client.history("AAPL")

    async def test_dropped_connection_sends_two_requests_and_raises(self):
        error = _curl_error(CurlECode.HTTP2)
        session = RecordedSession(errors={"AAPL": [error] * 4})
        with _yahoo(session):
            with pytest.raises(type(error)):
                await yahoo_client.history("AAPL")

        assert _chart_requests(session, "AAPL") == 2

    async def test_timeout_is_raised(self):
        error = _curl_error(CurlECode.OPERATION_TIMEDOUT)
        with _yahoo(RecordedSession(errors={"AAPL": [error]})):
            with pytest.raises(type(error)):
                await yahoo_client.history("AAPL")

    async def test_pence_are_converted_to_pounds(self):
        reply = edited_chart(currency="GBp", closes=[15000.0, 15050.0])
        with _yahoo(RecordedSession(replies={"HSBA.L": reply})):
            df = await yahoo_client.history("HSBA.L")

        assert df["close"].iloc[-1] == 150.50

    async def test_subunit_venue_without_a_currency_raises(self):
        """Without a currency, a pence-quoted listing has no derivable basis."""
        with _yahoo(RecordedSession(replies={"HSBA.L": edited_chart(currency=None)})):
            with pytest.raises(ValueError, match="currency basis"):
                await yahoo_client.history("HSBA.L")


class TestPeriodMap:
    def test_contains_expected_keys(self):
        expected = {"1d", "5d", "1w", "1mo", "3mo", "6mo", "1y", "2y", "5y", "ytd", "max"}
        assert set(PERIOD_MAP.keys()) == expected

    def test_1w_maps_to_5d(self):
        assert PERIOD_MAP["1w"] == "5d"


class TestBatchHistory:
    async def test_empty_symbols_returns_empty(self):
        assert await yahoo_client.batch_history([]) == {}

    async def test_returns_dataframes_per_symbol(self):
        with _yahoo(RecordedSession()):
            result = await yahoo_client.batch_history(["AAPL", "MSFT"])

        assert list(result) == ["AAPL", "MSFT"]
        assert list(result["AAPL"].index) == SESSIONS

    async def test_skips_symbol_with_too_few_rows(self):
        with _yahoo(RecordedSession(replies={"AAPL": edited_chart(closes=[100.0])})):
            assert await yahoo_client.batch_history(["AAPL"]) == {}

    async def test_pence_are_converted_to_pounds(self):
        reply = edited_chart(currency="GBp", closes=[15000.0, 15050.0])
        with _yahoo(RecordedSession(replies={"HSBA.L": reply})):
            result = await yahoo_client.batch_history(["HSBA.L"])

        assert result["HSBA.L"]["close"].iloc[-1] == 150.50

    async def test_subunit_venue_without_a_currency_is_skipped(self, caplog):
        """A pence-quoted listing without a currency must skip, not store 1:1."""
        with _yahoo(RecordedSession(replies={"HSBA.L": edited_chart(currency=None)})):
            result = await yahoo_client.batch_history(["HSBA.L", "AAPL"])

        assert list(result) == ["AAPL"]
        assert "no currency for HSBA.L" in caplog.text


def _curl_error(code: CurlECode) -> Exception:
    return code2error(code, "")(f"curl: ({int(code)})", code)


async def _fetch_against(session: RecordedSession, method: str, symbols: list[str]) -> list[str]:
    yahoo_client._invalidate_session()
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=session)):
        result = await getattr(yahoo_client, method)(symbols)
    yahoo_client._invalidate_session()
    return sorted(result)


@pytest.mark.parametrize("method", ["batch_history", "intraday", "intraday_history"])
class TestChartFailureIsolation:
    """One failed request costs what it was for, not the batch."""

    SYMBOLS = ["AAPL", "MSFT", "NVDA"]

    async def test_only_charts_are_requested(self, method):
        session = RecordedSession()

        await _fetch_against(session, method, self.SYMBOLS)

        assert [url.rsplit("/", 2)[-2] for url, _ in session.requests] == ["chart"] * 3

    async def test_connection_that_keeps_dropping_costs_that_symbol(self, method):
        session = RecordedSession(errors={"MSFT": [_curl_error(CurlECode.HTTP2)] * 4})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]
        assert _chart_requests(session, "MSFT") == 2

    async def test_reply_that_cannot_be_read_costs_that_symbol(self, method):
        broken = edited_chart("MSFT")
        broken["chart"]["result"][0]["indicators"] = {}
        session = RecordedSession(replies={"MSFT": broken})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]

    async def test_timed_out_symbol_is_logged_and_the_rest_return(self, method, caplog):
        session = RecordedSession(errors={"MSFT": [_curl_error(CurlECode.OPERATION_TIMEDOUT)]})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]
        assert "request for MSFT failed" in caplog.text

    async def test_dropped_connection_repeats_that_symbol(self, method):
        session = RecordedSession(errors={"MSFT": [_curl_error(CurlECode.HTTP2)]})

        assert await _fetch_against(session, method, self.SYMBOLS) == self.SYMBOLS

    async def test_symbol_without_data_is_left_out(self, method):
        session = RecordedSession(replies={"MSFT": recorded("chart_unknown")})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]

    async def test_reply_that_is_not_json_is_logged(self, method, caplog):
        session = RecordedSession(replies={"MSFT": ValueError("not JSON")})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]
        assert "request for MSFT failed" in caplog.text

    async def test_one_rejected_crumb_costs_one_symbol(self, method):
        # Not recorded: the ``finance.error`` shape that yahooquery 2.4.1's
        # ``_validate_response`` reads the description from.
        rejected = {"finance": {"result": None, "error": {"code": "Unauthorized", "description": "Invalid Crumb"}}}
        session = RecordedSession(replies={"MSFT": rejected})

        assert await _fetch_against(session, method, self.SYMBOLS) == ["AAPL", "NVDA"]
        assert not yahoo_client._throttle.is_blocked()
