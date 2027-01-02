---
type: Reference
title: The price store
description: How a fetched daily bar reaches the price table, and when a stored one is refetched or deleted.
---
# The price store

Every sync and heal job asks Yahoo for a symbol's daily bars and, when the bars
can reach today, its live quote. Both go to `store_frame` in
`backend/app/services/price_store.py`, the only way a fetched frame reaches the
price table. The rules it applies are in `backend/app/domain/session_quote.py`,
and the SQL is in `PriceRepository`, which raises the asset's price revision on
every write and delete.

## What is written

A forming bar is kept out of the table: `drop_unsettled` takes the frame's last bar off
when it belongs to the current session and that session is still open, or has
closed but the bar's close is more than 0.5% (`SESSION_MATCH_TOL`) off the live
price. Without a quote, or without its price or previous close, it takes off a
last bar dated on or after the venue's local date. A quote without a session date places the last bar by the one before
it, so a frame with a single bar is then written as it is.
The repository then skips bars with a missing price or an impossible shape.

While the only bar Yahoo has for a tracked symbol is taken off this way, nothing
is stored for it. Its prices, indicators and detail requests then answer 404 with
`FIRST_SESSION_UNSETTLED`, which the asset page shows.

## When a stored bar goes

An upsert can't remove a bar it didn't receive. So after writing,
`store_frame` judges the stored bars dated after the last one it wrote:

| Stored bar is dated | Deleted when |
| --- | --- |
| after the quote's session | the date is later than the venue's local date, or the calendar has no session on it |
| on the quote's session, market open | always |
| on the quote's session, market closed | its close doesn't match the live price |
| on the session before | its close doesn't match the previous close |
| earlier | never |

What the frame holds doesn't matter, so a reply that is cut short or lacks a
day deletes nothing by itself. A quote without a session date, or a missing
number that a row needs, deletes nothing there. Nothing is deleted without a
quote or when the frame wrote no bar. A range that ends before today gets no
quote.

A bar after the quote's session is judged by the calendar, because Yahoo's
quote can go back a session. A venue without a calendar, such as that of an FX
pair, a future or an unmapped index, has only the two rows on the quote's
session.

The split heal has a delete of its own, for bars Yahoo no longer prices and so
can't rebase onto the new share basis.

## When the price heal refetches

The price heal runs every 10 minutes over the assets in any group. It refetches
an asset's last month when its latest stored bar meets one of these:

* the table above contradicts it
* it is older than the session before the quote's, by the venue's calendar
* the table can't judge it, and its close matches neither the live price nor the
  previous close

The third only refetches. The bar is corrected when Yahoo sends that day again
and stays when it doesn't. A symbol that is still stale after its refetch waits
30 minutes, and a run refetches at most 10 symbols.
