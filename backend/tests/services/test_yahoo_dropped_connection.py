"""A Yahoo call whose connection breaks is tried once more on a new session."""

from unittest.mock import MagicMock, patch

import pytest
from curl_cffi import CurlECode
from curl_cffi.requests.exceptions import code2error

from app.services.yahoo.client import YahooClient
from app.services.yahoo.rate_limit import YahooThrottle

pytestmark = pytest.mark.asyncio(loop_scope="function")


def _curl_error(code: CurlECode) -> Exception:
    return code2error(code, "")(f"curl: ({int(code)})", code)


def _client() -> YahooClient:
    return YahooClient(throttle=YahooThrottle(min_interval=0.0))


def _ticker(price) -> MagicMock:
    ticker = MagicMock()
    type(ticker).price = property(lambda self: price() if callable(price) else price)
    return ticker


def _call(client: YahooClient):
    return client._call(lambda: client._ticker("AAPL").price, lambda: "fallback")


@pytest.mark.parametrize("code", [CurlECode.HTTP2, CurlECode.RECV_ERROR, CurlECode.GOT_NOTHING])
def test_dropped_connection_is_retried_on_a_new_session(code):
    def _drop():
        raise _curl_error(code)

    with patch("app.services.yahoo.client.Ticker", side_effect=[_ticker(_drop), _ticker("answer")]) as ticker:
        assert _call(_client()) == "answer"

    assert ticker.call_count == 2


def test_second_drop_is_raised():
    error = _curl_error(CurlECode.HTTP2)
    fetch = MagicMock(side_effect=error)

    with pytest.raises(type(error)):
        _client()._call(fetch, lambda: None)

    assert fetch.call_count == 2


@pytest.mark.parametrize("code", [CurlECode.COULDNT_CONNECT, CurlECode.OPERATION_TIMEDOUT])
def test_other_curl_errors_are_not_retried(code):
    error = _curl_error(code)
    fetch = MagicMock(side_effect=error)

    with pytest.raises(type(error)):
        _client()._call(fetch, lambda: None)

    assert fetch.call_count == 1


def test_empty_answer_is_not_retried():
    fetch = MagicMock(return_value={})

    assert _client()._call(fetch, lambda: None) == {}
    assert fetch.call_count == 1


async def test_earnings_retries_a_drop_and_still_gives_up_with_none():
    def _drop():
        raise _curl_error(CurlECode.HTTP2)

    ticker = MagicMock()
    type(ticker).calendar_events = property(lambda self: _drop())
    with patch("app.services.yahoo.client.Ticker", return_value=ticker) as factory:
        assert await _client().earnings("AAPL") is None

    assert factory.call_count == 2
