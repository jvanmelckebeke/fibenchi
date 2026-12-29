"""A session that serves replies recorded from Yahoo to the real ``yahooquery.Ticker``."""

import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote

# The quote endpoint and a 5-day daily chart per symbol.
FIXTURES = Path(__file__).parent.parent / "fixtures" / "yahoo"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


class RecordedSession:
    """Serves recorded replies by symbol.

    ``errors`` maps a symbol, or ``"quote"``, to the exceptions its next
    requests raise. A symbol in ``replies`` gets that chart reply instead.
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
            response.json.return_value = self.replies.get(symbol) or recorded(f"chart_{symbol}")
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
