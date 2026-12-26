"""Yahoo calls that overlap in time, against the real ``yahooquery.Ticker``."""

import asyncio
import threading
from functools import partial
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest
from yahooquery import Ticker

from app.services.yahoo import yahoo_client

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _FakeSession:
    """Answers quote and chart requests, holding chart replies until two calls
    are in flight at once."""

    def __init__(self):
        self._both_in_flight = threading.Barrier(2, timeout=5)

    def get(self, url, params=None, **kwargs):
        response = MagicMock(url=url)
        if "getcrumb" in url:
            response.text = "crumb"
        elif "/chart/" in url:
            self._both_in_flight.wait()
            meta = {
                "dataGranularity": "1d",
                "exchangeTimezoneName": "America/New_York",
                "regularMarketTime": 1750257000,
            }
            bars = {k: [10.0, 11.0, 12.0] for k in ("open", "high", "low", "close", "volume")}
            result = {"meta": meta, "timestamp": [1750084200, 1750170600, 1750257000], "indicators": {"quote": [bars]}}
            response.url = f"{url}?symbol={unquote(url.rsplit('/', 1)[-1])}"
            response.json.return_value = {"chart": {"result": [result], "error": None}}
        else:
            quotes = [{"symbol": s, "currency": "USD"} for s in params["symbols"].split(",")]
            response.json.return_value = {"quoteResponse": {"result": quotes, "error": None}}
        return response


async def test_concurrent_calls_keep_their_own_symbols():
    first, second = ["AAPL", "MSFT"], ["NVDA", "AMD"]
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=_FakeSession())):
        results = await asyncio.gather(yahoo_client.batch_history(first), yahoo_client.batch_history(second))

    assert [sorted(r) for r in results] == [sorted(first), sorted(second)]
