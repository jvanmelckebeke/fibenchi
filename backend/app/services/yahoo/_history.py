"""OHLCV history operations on :class:`YahooClient`."""

import asyncio
import logging
from datetime import date, timedelta

import pandas as pd
from yahooquery.utils import convert_to_timestamp

from app.services.yahoo._base import _YahooBase
from app.services.yahoo._chart import read_chart
from app.services.yahoo._parsers import PERIOD_MAP, normalize_date_index
from app.services.yahoo.currency import _normalize_ohlcv_df, resolve_currency
from app.services.yahoo.normalize import normalize_frame
from app.services.yahoo.rate_limit import check_crumb

logger = logging.getLogger(__name__)


def _range_params(start: date | None = None, end: date | None = None) -> dict:
    """``period1``/``period2`` as ``Ticker.history`` computes them."""
    return {
        "period1": convert_to_timestamp(start),
        "period2": convert_to_timestamp(end, start=False),
    }


class _HistoryMixin(_YahooBase):
    async def history(
        self,
        symbol: str,
        period: str = "3mo",
        interval: str = "1d",
        start: date | None = None,
        last: date | None = None,
    ) -> pd.DataFrame:
        """Fetch OHLCV history for a single symbol.

        Subunit currencies (e.g. ``GBp``) are converted to main units, then
        ``normalize_frame`` applies every provider-quirk fix this symbol's
        instrument kind calls for — so the frame is continuous in one unit
        end to end and carries no quirk a caller has to know about.

        ``start`` and ``last`` are both included.

        Raises :class:`ValueError` when Yahoo returns no data or the
        breaker is open.
        """

        def _fetch() -> pd.DataFrame:
            if start and last:
                # Yahoo leaves the end of a range out.
                params = _range_params(start, last + timedelta(days=1))
            else:
                normalized = PERIOD_MAP.get(period.lower(), period).lower()
                params = _range_params() if normalized == "max" else {"range": normalized}
            params["interval"] = interval.lower()

            replies = self._chart_reply(symbol, params)
            check_crumb(replies)
            chart = read_chart(self._ticker(symbol), symbol, replies[symbol], params)
            if chart is None:
                raise ValueError(f"No data found for {symbol}")

            _, divisor = resolve_currency(chart.meta, symbol)
            if divisor is None:
                raise ValueError(f"Unknown currency basis for {symbol} — Yahoo sent no currency")
            df = _normalize_ohlcv_df(chart.frame, divisor)
            df = normalize_frame(df, symbol)
            return normalize_date_index(df)

        def _fallback() -> pd.DataFrame:
            raise ValueError(f"Yahoo unavailable — cannot fetch history for {symbol}")

        return await asyncio.to_thread(self._call, _fetch, _fallback)

    async def batch_history(
        self,
        symbols: list[str],
        period: str = "1y",
    ) -> dict[str, pd.DataFrame]:
        """Fetch OHLCV for many symbols in one batch.

        Currency conversion and ``normalize_frame`` run per symbol, as in
        :meth:`history`. A symbol whose request or frame fails is logged and
        left out, and the others are returned. Returns ``{}`` when the breaker
        is open or Yahoo returns no data.
        """
        if not symbols:
            return {}

        normalized = PERIOD_MAP.get(period.lower(), period)
        params = {"range": normalized.lower(), "interval": "1d"}

        def _fetch() -> dict[str, pd.DataFrame]:
            data = self._charts(symbols, params)
            out: dict[str, pd.DataFrame] = {}
            for sym in symbols:
                if sym not in data:
                    continue
                try:
                    chart = read_chart(self._ticker(sym), sym, data[sym], params)
                    if chart is None:
                        continue
                    df = chart.frame
                    if len(df) < 2:
                        logger.debug("batch_history: %s returned %d rows; skipping", sym, len(df))
                        continue
                    _, divisor = resolve_currency(chart.meta, sym)
                    if divisor is None:
                        logger.warning(
                            "batch_history: no currency for %s and its venue quotes in "
                            "subunits; skipping rather than guessing a basis",
                            sym,
                        )
                        continue
                    df = _normalize_ohlcv_df(df, divisor)
                    df = normalize_frame(df, sym)
                    out[sym] = normalize_date_index(df)
                except Exception as exc:
                    logger.warning("batch_history: %s failed; skipping: %r", sym, exc)
            return out

        return await asyncio.to_thread(self._call, _fetch, lambda: {})
