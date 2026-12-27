"""Yahoo calls that overlap in time, against the real ``yahooquery.Ticker``."""

import asyncio
import json
import threading
from functools import partial
from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import unquote

import pytest
from yahooquery import Ticker

from app.services.yahoo import yahoo_client

pytestmark = pytest.mark.asyncio(loop_scope="function")

# Replies recorded from Yahoo: the quote endpoint and a 5-day daily chart per symbol.
FIXTURES = Path(__file__).parent.parent / "fixtures" / "yahoo"


def _recorded(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class _FakeSession:
    """Serves recorded replies by symbol, holding chart replies until two calls
    are in flight at once."""

    def __init__(self):
        self._both_in_flight = threading.Barrier(2, timeout=5)

    def get(self, url, params=None, **kwargs):
        response = MagicMock(url=url)
        if "getcrumb" in url:
            response.text = "crumb"
        elif "/chart/" in url:
            self._both_in_flight.wait()
            symbol = unquote(url.rsplit("/", 1)[-1])
            response.url = f"{url}?symbol={symbol}"
            response.json.return_value = _recorded(f"chart_{symbol}")
        else:
            wanted = params["symbols"].split(",")
            reply = _recorded("quote")
            body = reply["quoteResponse"]
            body["result"] = [q for q in body["result"] if q["symbol"] in wanted]
            response.json.return_value = reply
        return response


async def test_concurrent_calls_keep_their_own_symbols():
    first, second = ["AAPL", "MSFT"], ["NVDA", "AMD"]
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=_FakeSession())):
        results = await asyncio.gather(yahoo_client.batch_history(first), yahoo_client.batch_history(second))

    assert [sorted(r) for r in results] == [sorted(first), sorted(second)]
