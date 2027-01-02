"""One symbol's chart reply, read into its bars and its ``meta``."""

from typing import NamedTuple

import pandas as pd


class Chart(NamedTuple):
    frame: pd.DataFrame
    meta: dict


def read_chart(ticker, symbol: str, reply: dict | str, params: dict) -> Chart | None:
    """Bars and ``meta`` from ``reply``, or ``None`` when Yahoo sent no bars.

    ``ticker`` must be for ``symbol`` alone: yahooquery's frame builder looks
    up every symbol of its ``Ticker`` in the data it is given.
    """
    if not isinstance(reply, dict) or "timestamp" not in reply:
        return None
    hist = ticker._historical_data_to_dataframe({symbol: reply}, params, True)
    if hist.empty:
        return None
    return Chart(hist.loc[symbol].copy(), reply["meta"])
