"""The only way a fetched price frame reaches the price table."""

import logging

import pandas as pd
from sqlalchemy.ext.asyncio import AsyncSession

from app.domain import AssetRef
from app.domain.session_quote import SessionQuote, contradicts, drop_unsettled
from app.repositories.price_repo import PriceRepository

logger = logging.getLogger(__name__)


async def store_frame(db: AsyncSession, ref: AssetRef, df: pd.DataFrame, quote: SessionQuote | None) -> int:
    """Write the frame's settled bars and delete stored bars proven wrong.

    An upsert can't remove a bar it didn't receive, so a partial stored by an
    earlier sync would survive. A stored bar dated after the last one written
    is therefore deleted when the quote or the venue's calendar contradicts it,
    whatever the frame holds. A frame that skips or lacks a day proves nothing
    about it. Without a quote, or when nothing was written, nothing is deleted.

    Returns the number of bars written.
    """
    repo = PriceRepository(db)
    written = await repo.upsert_prices(ref, drop_unsettled(df, ref, quote))
    if written and quote is not None:
        await _delete_contradicted(repo, ref, max(written), quote)
    return len(written)


async def _delete_contradicted(repo: PriceRepository, ref: AssetRef, last_written, quote: SessionQuote) -> None:
    wrong = [
        (bar_date, close)
        for bar_date, close in await repo.get_closes_after(ref.id, last_written)
        if contradicts(quote, ref, bar_date, close) is True
    ]
    if not wrong:
        return
    await repo.delete_prices_on(ref.id, [bar_date for bar_date, _ in wrong])
    for bar_date, close in wrong:
        logger.info(
            "%s: deleted the stored bar of %s (close %s), contradicted by the %s quote "
            "(price %s, previous_close %s, market %s)",
            ref,
            bar_date,
            close,
            quote.session_date,
            quote.price,
            quote.previous_close,
            quote.market_state,
        )
