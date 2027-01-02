"""A session that serves replies recorded from Yahoo to the real ``yahooquery.Ticker``."""

import copy
import json
from pathlib import Path
from unittest.mock import MagicMock
from urllib.parse import unquote

# The quote endpoint, and a 5-day daily chart per symbol.
FIXTURES = Path(__file__).parent.parent / "fixtures" / "yahoo"


def recorded(name: str) -> dict:
    return json.loads((FIXTURES / f"{name}.json").read_text())


def edited_chart(
    symbol: str = "AAPL",
    *,
    timestamps: list[int] | None = None,
    closes: list[float] | None = None,
    **meta,
) -> dict:
    """A recorded chart reply with other ``meta`` entries or bars.

    A ``meta`` entry of ``None`` is left out, as Yahoo leaves out what it lacks.
    """
    reply = recorded(f"chart_{symbol}")
    result = reply["chart"]["result"][0]
    result["meta"] = {k: v for k, v in {**result["meta"], **meta}.items() if v is not None}
    if closes is not None:
        stamps = timestamps or result["timestamp"][: len(closes)]
        result["timestamp"] = stamps
        result["indicators"] = {
            "quote": [{**{c: closes for c in ("open", "high", "low", "close")}, "volume": [1000] * len(closes)}]
        }
    return reply


def _within(reply: dict, start: int, end: int) -> dict:
    """``reply`` cut to the bars Yahoo sends for ``period1``/``period2``: the end is left out."""
    result = reply["chart"]["result"][0]
    keep = [i for i, ts in enumerate(result["timestamp"]) if start <= ts < end]
    result["timestamp"] = [result["timestamp"][i] for i in keep]
    for series in result["indicators"].values():
        series[0] = {name: [values[i] for i in keep] for name, values in series[0].items()}
    return reply


class RecordedSession:
    """Serves recorded replies by symbol, and lists what it was asked in ``requests``.

    ``errors`` maps a symbol, or ``"quote"``, to the exceptions its next
    requests raise. A symbol in ``replies`` gets that chart reply instead, and
    an exception there is what reading the reply raises.
    """

    def __init__(self, errors: dict | None = None, replies: dict | None = None):
        self.errors = errors or {}
        self.replies = replies or {}
        self.requests: list[tuple[str, dict]] = []

    def get(self, url, params=None, **kwargs):
        response = MagicMock(url=url)
        if "getcrumb" not in url:
            self.requests.append((url, dict(params or {})))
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
                if params and "period1" in params:
                    reply = _within(copy.deepcopy(reply), int(params["period1"]), int(params["period2"]))
                response.json.return_value = reply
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
