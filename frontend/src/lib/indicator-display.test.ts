import { describe, it, expect } from "vitest"
import { indicatorDisplay } from "./indicator-display"
import { getDescriptorByField } from "./indicator-registry"
import { snapshotFromRow } from "./indicator-value"
import type { IndicatorSummary, Quote } from "@/lib/types"

/** Newest first; the index is how far behind the live session a bar sits. */
const SESSIONS = ["2026-08-11", "2026-08-10", "2026-08-07", "2026-08-06"]

const q = (over: Partial<Quote> = {}): Quote => ({
  symbol: "X",
  price: 102,
  previous_close: 100,
  change: 2,
  change_percent: 2,
  volume: 600,
  avg_volume: 5000,
  currency: "USD",
  market_state: "REGULAR",
  session_date: SESSIONS[0],
  recent_sessions: SESSIONS,
  volume_pace: 0.5,
  ...over,
})

const values = { vnr: 0.4, vnr_sigma: 0.01, rvol: 0.9, avg_volume: 1000 }

const row = (date: string, over: Record<string, number | null> = {}) =>
  snapshotFromRow({ date, close: 100, values: { ...values, ...over } })

const show = (field: string, quote: Quote | undefined, snapshot: IndicatorSummary) =>
  indicatorDisplay(field, getDescriptorByField(field), quote, snapshot, "USD")

describe("indicatorDisplay on a detail row and a table snapshot", () => {
  // What the group table and the card get from the API for the same bar.
  const snapshot: IndicatorSummary = {
    close: 100,
    as_of: SESSIONS[1],
    change_pct: 1,
    bars: 300,
    values,
  }

  it.each(["vnr", "rvol"])("gives the same live %s", (field) => {
    expect(show(field, q(), row(SESSIONS[1]))).toEqual(show(field, q(), snapshot))
  })

  it("scores both live, with RVOL over the row's 20-day average", () => {
    expect(show("vnr", q(), row(SESSIONS[1])).text).toBe("2.00σ")
    expect(show("rvol", q(), row(SESSIONS[1])).value).toBe(600 / 1000 / 0.5)
  })

  it("names the session of a value two or more sessions behind", () => {
    const shown = show("rvol", q({ volume_pace: null }), row(SESSIONS[2]))
    expect(shown.title).toContain(SESSIONS[2])
    expect(shown.behind).toBe(true)
  })

  it("scores σ-Move live over a gap bar with no stored value", () => {
    const shown = show("vnr", q(), row(SESSIONS[0], { vnr: null, vnr_gap_sessions: 3 }))
    expect(shown.value).toBeCloseTo(2)
  })

  it("explains a withheld value", () => {
    const shown = show("vnr", undefined, row(SESSIONS[0], { vnr: null, vnr_gap_sessions: 3 }))
    expect(shown.value).toBeNull()
    expect(shown.title).toContain("gap")
  })

  it("shows the stored value for a symbol with no quote", () => {
    expect(show("vnr", undefined, row(SESSIONS[1]))).toMatchObject({
      value: 0.4,
      behind: false,
      title: undefined,
    })
  })
})

describe("snapshotFromRow", () => {
  it("dates the snapshot by the row and claims no bar count", () => {
    expect(snapshotFromRow({ date: SESSIONS[1], close: 100, values })).toEqual({
      close: 100,
      as_of: SESSIONS[1],
      change_pct: null,
      bars: null,
      values,
    })
  })
})
