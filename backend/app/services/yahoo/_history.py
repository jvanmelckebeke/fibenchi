"""OHLCV history operations on :class:`YahooClient`."""

import asyncio
import logging
from datetime import date, timedelta

import pandas as pd

from app.services.yahoo._base import _YahooBase
from app.services.yahoo._parsers import PERIOD_MAP, normalize_date_index
from app.services.yahoo.currency import _normalize_ohlcv_df, resolve_currency
from app.services.yahoo.normalize import normalize_frame
from app.services.yahoo.rate_limit import CrumbRejected, check_crumb

logger = logging.getLogger(__name__)


def padded_history_frame(ticker, data, params: dict, symbols: list[str]) -> pd.DataFrame:
    """``Ticker._historical_data_to_dataframe`` minus the KeyError.

    yahooquery indexes ``data[symbol]`` for every requested symbol, so a
    symbol Yahoo omitted *entirely* from the chart response — distinct from
    the handled case of an error payload under the symbol's key — raises
    KeyError and takes the whole batch down with it (staging 2026-08-05: an
    omitted 2914.T aborted a full 82-symbol intraday sync; an omitted
    IWDA.AS 500'd holdings-indicators). Padding the omitted symbols with an
    empty payload makes yahooquery filter them like any other no-data
    symbol, degrading one omission to one missing symbol.
    """
    if isinstance(data, dict):
        missing = [s for s in symbols if s not in data]
        if missing:
            logger.warning(
                "Yahoo chart response omitted %d/%d symbol(s): %s",
                len(missing),
                len(symbols),
                ", ".join(sorted(missing)),
            )
            data = {**data, **{s: {} for s in missing}}
    return ticker._historical_data_to_dataframe(data, params, True)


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
            ticker = self._ticker(symbol)
            try:
                if start and last:
                    # Yahoo leaves the end of a range out.
                    end = last + timedelta(days=1)
                    df = ticker.history(start=str(start), end=str(end), interval=interval)
                else:
                    normalized = PERIOD_MAP.get(period.lower(), period)
                    df = ticker.history(period=normalized, interval=interval)
            except KeyError:
                # Yahoo omitted the (only) symbol from its own chart response —
                # for a single-symbol fetch that simply is "no data".
                raise ValueError(f"No data found for {symbol}") from None

            if isinstance(df, dict):
                # Yahoo returns a per-symbol dict on error; check for crumb
                check_crumb(df)
                raise ValueError(f"No data found for {symbol}")
            if df.empty:
                raise ValueError(f"No data found for {symbol}")

            if isinstance(df.index, pd.MultiIndex):
                df = df.reset_index().set_index("date")

            quote_data = ticker.quotes
            price_info = quote_data.get(symbol, {}) if isinstance(quote_data, dict) else {}
            info = price_info if isinstance(price_info, dict) else {}
            _, divisor = resolve_currency(info, symbol)
            if divisor is None:
                raise ValueError(f"Unknown currency basis for {symbol} — Yahoo sent no currency")
            df = _normalize_ohlcv_df(df, divisor)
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

        def _chart(sym: str) -> tuple:
            ticker = self._ticker(sym)
            # The chart endpoint is called directly (what ``ticker.history``
            # does internally for a period fetch) so the raw response can be
            # padded before frame-building: a symbol Yahoo omitted must not
            # raise KeyError.
            return ticker, ticker._get_data("chart", params)

        def _fetch() -> dict[str, pd.DataFrame]:
            # ``quotes`` is one batched HTTP call regardless of N, vs.
            # ``price`` which fans out per symbol via quoteSummary. Without it,
            # ``resolve_currency`` falls back to the venue and skips the ones
            # it can't be sure of.
            try:
                price_data = self._reconnecting(lambda: self._ticker(symbols).quotes)
            except Exception:
                logger.warning("batch_history: quote request failed", exc_info=True)
                price_data = {}

            out: dict[str, pd.DataFrame] = {}
            # One chart request per symbol: yahooquery given the whole list
            # sends them in turn and loses every reply when one raises.
            for sym in symbols:
                try:
                    ticker, data = self._reconnecting(lambda: _chart(sym))
                    check_crumb(data)
                    hist = padded_history_frame(ticker, data, params, [sym])
                    if hist.empty:
                        continue
                    if isinstance(hist.index, pd.MultiIndex):
                        df = hist.loc[sym].copy()
                    else:
                        df = hist.copy()
                    if df.empty or len(df) < 2:
                        logger.debug("batch_history: %s returned %d rows; skipping", sym, len(df))
                        continue
                    info = price_data.get(sym, {}) if isinstance(price_data, dict) else {}
                    info = info if isinstance(info, dict) else {}
                    _, divisor = resolve_currency(info, sym)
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
                except CrumbRejected:
                    # Yahoo is blocking us, not this symbol: ``_call`` handles it.
                    raise
                except Exception as exc:
                    logger.warning("batch_history: %s failed; skipping: %r", sym, exc)
            return out

        return await asyncio.to_thread(self._call, _fetch, lambda: {})
