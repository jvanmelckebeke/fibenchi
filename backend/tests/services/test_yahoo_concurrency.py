"""Yahoo calls that overlap in time, against the real ``yahooquery.Ticker``."""

import asyncio
import threading
from functools import partial
from unittest.mock import patch

import pytest
from yahooquery import Ticker

from app.services.yahoo import yahoo_client
from tests.services.yahoo_fakes import RecordedSession

pytestmark = pytest.mark.asyncio(loop_scope="function")


class _FakeSession(RecordedSession):
    """Holds chart replies until two calls are in flight at once."""

    def __init__(self):
        super().__init__()
        self._both_in_flight = threading.Barrier(2, timeout=5)

    def get(self, url, params=None, **kwargs):
        if "/chart/" in url:
            self._both_in_flight.wait()
        return super().get(url, params=params, **kwargs)


async def test_concurrent_calls_keep_their_own_symbols():
    first, second = ["AAPL", "MSFT"], ["NVDA", "AMD"]
    with patch("app.services.yahoo.client.Ticker", partial(Ticker, session=_FakeSession())):
        results = await asyncio.gather(yahoo_client.batch_history(first), yahoo_client.batch_history(second))

    assert [sorted(r) for r in results] == [sorted(first), sorted(second)]
