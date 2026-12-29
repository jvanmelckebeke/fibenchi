"""A session that serves replies recorded from Yahoo to the real ``yahooquery.Ticker``."""

import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote

# The quote endpoint, and per symbol a 5-day daily chart and the price summary.
FIXTURES = Path(__file__).parent.parent / "fixtures" / "yahoo"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class RecordedSession:
    """Serves recorded replies by symbol.

    ``errors`` maps a symbol, or ``"quote"``, to the exceptions its next
    requests raise. A symbol in ``replies`` gets that chart reply instead, and
    an exception there is what reading the reply raises.
    """

    def __init__(self, errors: dict | None = None, replies: dict | None = None):
        self.errors = errors or {}
        self.replies = replies or {}

    def get(self, url, params=None, **kwargs):
        response = MagicMock(url=url)
        if "getcrumb" in url:
            response.text = "crumb"
        elif "/chart/" in url:
            symbol = unquote(url.rsplit("/", 1)[-1])
            self._raise_queued(symbol)
            response.url = f"{url}?symbol={symbol}"
            reply = self.replies.get(symbol) or recorded(f"chart_{symbol}")
            if isinstance(reply, Exception):
                response.json.side_effect = reply
            else:
                response.json.return_value = reply
        elif "/quoteSummary/" in url:
            response.json.return_value = recorded(f"price_{unquote(url.rsplit('/', 1)[-1])}")
        else:
            self._raise_queued("quote")
            wanted = params["symbols"].split(",")
            reply = recorded("quote")
            body = reply["quoteResponse"]
            body["result"] = [q for q in body["result"] if q["symbol"] in wanted]
            response.json.return_value = reply
        return response

    def _raise_queued(self, key: str) -> None:
        if self.errors.get(key):
            raise self.errors[key].pop(0)
