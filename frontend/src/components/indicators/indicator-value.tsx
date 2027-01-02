import { getNumericValue, type IndicatorDescriptor } from "@/lib/indicator-registry"
import { BEHIND_CLASS, indicatorDisplay } from "@/lib/indicator-display"
import type { IndicatorSummary, Quote } from "@/lib/types"

// ---------------------------------------------------------------------------
// Shared indicator value display
// ---------------------------------------------------------------------------

/**
 * Renders the numeric value (with color, currency prefix, and optional
 * sub-value rows) for a single indicator descriptor. Used by both the
 * detail-page indicator cards and the dashboard mini-indicator cards.
 *
 * This component renders **only** the value portion — callers provide their
 * own container, label, and interaction affordances.
 *
 * @param compact  - smaller text sizes for card use
 * @param expanded - when true, uses fuller labels (e.g. "MACD" vs "M")
 */
export function IndicatorValue({
  descriptor,
  quote,
  snapshot,
  currency,
  compact,
  expanded,
}: {
  descriptor: IndicatorDescriptor
  quote?: Quote
  snapshot?: IndicatorSummary
  currency?: string
  compact?: boolean
  expanded?: boolean
}) {
  const mainField = descriptor.series[0]?.field ?? descriptor.fields[0]
  const main = indicatorDisplay(mainField, descriptor, quote, snapshot, currency)
  const values = snapshot?.values
  const sizeClass = compact ? "text-sm" : "text-2xl"
  const subSize = compact ? "text-[10px]" : "text-xs"
  const subGap = compact ? "gap-2" : "gap-3"

  return (
    <div className="flex flex-col">
      <span
        className={`${sizeClass} font-semibold tabular-nums ${main.colorClass} ${main.behind ? BEHIND_CLASS : ""}`}
        title={main.title}>
        {main.text}
      </span>

      {/* ADX: show +DI / -DI below the main value */}
      {main.value != null && descriptor.id === "adx" && (
        <div
          className={`flex ${expanded ? "justify-center" : ""} ${subGap} mt-0.5 tabular-nums ${subSize}`}>
          <span className="text-emerald-500">
            +DI {getNumericValue(values, "plus_di")?.toFixed(1) ?? "--"}
          </span>
          <span className="text-red-500">
            -DI {getNumericValue(values, "minus_di")?.toFixed(1) ?? "--"}
          </span>
        </div>
      )}

      {/* MACD: show line + signal below histogram */}
      {main.value != null && descriptor.id === "macd" && (
        <div
          className={`flex ${expanded ? "justify-center" : ""} ${subGap} mt-0.5 tabular-nums ${subSize}`}>
          <span className="text-sky-400">
            <span className="text-muted-foreground">{expanded ? "MACD" : "M"}</span>{" "}
            {getNumericValue(values, "macd")?.toFixed(2) ?? "--"}
          </span>
          <span className="text-orange-400">
            <span className="text-muted-foreground">{expanded ? "Signal" : "S"}</span>{" "}
            {getNumericValue(values, "macd_signal")?.toFixed(2) ?? "--"}
          </span>
        </div>
      )}
    </div>
  )
}
