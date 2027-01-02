"""1-minute intraday bars on :class:`YahooClient`."""

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime

import pandas as pd

from app.services.yahoo._base import _YahooBase
from app.services.yahoo._chart import read_chart
from app.services.yahoo.currency import resolve_currency

logger = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class ProviderIntradayBar:
    """One raw 1-minute bar as fetched from Yahoo.

    Provider-internal transport shape: divisor-normalised but not yet
    session-classified — :mod:`app.services.intraday` classifies (using
    ``tz_name`` as a venue-less fallback) and persists, at which point the
    bar becomes an :class:`~app.models.intraday.IntradayPrice` row.
    """

    timestamp: datetime  # tz-aware
    price: float
    volume: int
    tz_name: str | None


class _IntradayMixin(_YahooBase):
    async def intraday(self, symbols: list[str]) -> dict[str, list[ProviderIntradayBar]]:
        """Fetch 1-minute intraday bars including pre/post-market.

        Returns ``{symbol: [ProviderIntradayBar, ...]}``. Bars are
        divisor-normalised but NOT session-classified — that's the caller's
        job (uses exchange-hours which live in :mod:`app.services.intraday`).
        """
        if not symbols:
            return {}

        def _fetch() -> dict[str, list[ProviderIntradayBar]]:
            params = {"range": "1d", "interval": "1m", "includePrePost": "true"}
            data = self._charts(symbols, params)

            out: dict[str, list[ProviderIntradayBar]] = {}
            for sym in symbols:
                if sym not in data:
                    continue
                if isinstance(data[sym], str):
                    logger.debug("Yahoo intraday error for %s: %s", sym, data[sym])
                try:
                    chart = read_chart(self._ticker(sym), sym, data[sym], params)
                    if chart is None:
                        logger.debug("No intraday data returned by Yahoo for %s", sym)
                        continue
                    df = chart.frame

                    _, divisor = resolve_currency(chart.meta, sym)
                    if divisor is None:
                        logger.warning(
                            "intraday: no currency for %s and its venue quotes in "
                            "subunits; skipping rather than guessing a basis",
                            sym,
                        )
                        continue
                    tz_name = chart.meta.get("exchangeTimezoneName")

                    bars: list[ProviderIntradayBar] = []
                    for idx, row in df.iterrows():
                        ts = pd.Timestamp(idx)
                        if ts.tzinfo is None:
                            ts = ts.tz_localize("America/New_York")
                        dt = ts.to_pydatetime()

                        # Drop synthetic "current price" echo bars at
                        # non-minute-boundary timestamps. Real 1m bars
                        # land on exact minute boundaries.
                        if int(dt.timestamp()) % 60 != 0:
                            continue

                        close_val = float(row["close"])
                        if divisor != 1:
                            close_val = close_val / divisor

                        bars.append(
                            ProviderIntradayBar(
                                timestamp=dt,
                                price=round(close_val, 4),
                                volume=int(row["volume"]) if pd.notna(row.get("volume", None)) else 0,
                                tz_name=tz_name,
                            )
                        )
                    if bars:
                        out[sym] = bars
                except Exception as exc:
                    logger.warning("Failed to parse intraday data for %s: %r", sym, exc)
            return out

        return await asyncio.to_thread(self._call, _fetch, lambda: {})

    async def intraday_history(
        self,
        symbols: list[str],
        *,
        days: int = 60,
        interval: str = "5m",
    ) -> dict[str, pd.DataFrame]:
        """Fetch several sessions of intraday bars, for fitting volume curves.

        Regular hours only (no ``includePrePost``): the curve describes the
        continuous session between the opening and closing auctions, and
        pre/post prints would be credited to buckets they never traded in.

        Returns ``{symbol: DataFrame}`` indexed by tz-aware timestamp with a
        ``volume`` column. Volume needs no currency divisor, so unlike
        :meth:`intraday` this skips the price normalisation entirely — the
        frames are never used for prices.

        Yahoo serves 5m bars for 60 days and 1m for 7; asking for more of
        either silently returns less, so the caller's ``days`` is a ceiling
        rather than a promise.
        """
        if not symbols:
            return {}

        def _fetch() -> dict[str, pd.DataFrame]:
            params = {"range": f"{days}d", "interval": interval}
            data = self._charts(symbols, params)

            out: dict[str, pd.DataFrame] = {}
            for sym in symbols:
                if sym not in data:
                    continue
                try:
                    chart = read_chart(self._ticker(sym), sym, data[sym], params)
                except Exception as exc:
                    logger.warning("Failed to parse intraday history for %s: %r", sym, exc)
                    continue
                if chart is None or "volume" not in chart.frame.columns:
                    continue
                out[sym] = chart.frame
            return out

        return await asyncio.to_thread(self._call, _fetch, lambda: {})
