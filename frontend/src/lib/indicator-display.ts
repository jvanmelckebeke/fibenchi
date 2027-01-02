/**
 * How one indicator value reads on screen: text, colour and tooltip.
 *
 * `indicator-value.ts` decides which number a cell is entitled to. The group
 * table, asset card, stats panel, indicator cards and sub-chart legend word it
 * here. The holdings grid and the portfolio board don't.
 */

import { formatPrice } from "@/lib/format"
import { formatIndicatorField, type IndicatorDescriptor } from "@/lib/indicator-registry"
import {
  indicatorWithheldTitle,
  isAbnormallyBehind,
  resolveIndicatorValue,
  settledSessionTitle,
} from "@/lib/indicator-value"
import { sigmaExDiv } from "@/lib/sigma"
import type { IndicatorSummary, Quote } from "@/lib/types"

/** Marks a value from a session the quote left two or more sessions ago. */
export const BEHIND_CLASS = "underline decoration-dotted underline-offset-4 opacity-60"

export interface IndicatorDisplay {
  /** The resolved number, or null when it is withheld. */
  value: number | null
  text: string
  colorClass: string
  title: string | undefined
  behind: boolean
}

export function indicatorDisplay(
  field: string,
  descriptor: IndicatorDescriptor | undefined,
  quote: Quote | undefined,
  snapshot: IndicatorSummary | undefined,
  currency?: string
): IndicatorDisplay {
  const resolved = resolveIndicatorValue(field, quote, snapshot)
  if (resolved.status === "withheld" || !descriptor) {
    return {
      value: null,
      text: "\u2014",
      colorClass: "text-muted-foreground",
      title:
        resolved.status === "withheld"
          ? (indicatorWithheldTitle(field, resolved.reason) ?? undefined)
          : undefined,
      behind: false,
    }
  }

  const { value } = resolved
  const { text, colorClass } = formatIndicatorField(
    field,
    descriptor,
    { ...snapshot?.values, [field]: value },
    currency
  )
  // On an ex-date the σ and the change % beside it disagree by the dividend,
  // because only one of them counts the cash.
  const exDiv = field === "vnr" ? sigmaExDiv(resolved, snapshot) : null
  const paidIn = currency ?? quote?.currency
  const title = [
    descriptor.compactFormat ? value.toLocaleString() : null,
    settledSessionTitle(descriptor.shortLabel, resolved, snapshot),
    exDiv != null
      ? `Ex-dividend ${paidIn ? formatPrice(exDiv, paidIn) : exDiv} per share. σ-Move scores the total return, so the payout's price drop is not counted as a move; the change % beside it still is a price move.`
      : null,
  ]
    .filter(Boolean)
    .join(" — ")

  return {
    value,
    text,
    colorClass,
    title: title || undefined,
    behind: isAbnormallyBehind(resolved),
  }
}
