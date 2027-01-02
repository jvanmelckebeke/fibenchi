import { useMemo, useCallback } from "react"
import type { Price, Indicator, Annotation, AssetType, Quote } from "@/lib/api"
import { ChartSyncProvider } from "./chart-sync-provider"
import { CandlestickChart } from "./candlestick-chart"
import { SubChart } from "./sub-chart"
import { IndicatorCards } from "./indicator-cards"
import {
  getSubChartDescriptors,
  getCardDescriptors,
  isVisibleAt,
  type Placement,
} from "@/lib/indicator-registry"

const SUB_CHART_DESCRIPTORS = getSubChartDescriptors()
const CARD_DESCRIPTORS = getCardDescriptors(true)

interface PriceChartProps {
  prices: Price[]
  indicators: Indicator[]
  annotations: Annotation[]
  /** Placement-based visibility matrix. Missing keys fall back to descriptor defaults. */
  indicatorVisibility?: Record<string, Placement[]>
  /** Indicator IDs to exclude regardless of visibility settings. */
  excludeIndicators?: string[]
  chartType?: "candle" | "line"
  mainChartHeight?: number
  /** ISO 4217 currency code for formatting price-denominated indicators (e.g. ATR). */
  currency?: string
  /** Asset type — indices have no meaningful volume, so the bars are suppressed. */
  assetType?: AssetType
  /** Live quote, for the current values on the indicator cards and legends. */
  quote?: Quote
}

export function PriceChart({
  prices,
  indicators,
  annotations,
  indicatorVisibility,
  excludeIndicators,
  chartType = "candle",
  mainChartHeight = 400,
  currency,
  assetType,
  quote,
}: PriceChartProps) {
  const effectiveExcludes = useMemo(() => {
    const base = excludeIndicators ?? []
    return assetType === "index" ? [...base, "volume"] : base
  }, [excludeIndicators, assetType])

  const isVisible = useCallback(
    (id: string) => {
      if (effectiveExcludes.includes(id)) return false
      return isVisibleAt(indicatorVisibility, id, "detail_chart")
    },
    [indicatorVisibility, effectiveExcludes]
  )

  const enabledSubCharts = useMemo(
    () => SUB_CHART_DESCRIPTORS.filter((d) => isVisible(d.id)),
    [isVisible]
  )

  const enabledCards = useMemo(
    () => CARD_DESCRIPTORS.filter((d) => isVisibleAt(indicatorVisibility, d.id, "detail_card")),
    [indicatorVisibility]
  )

  const hasSubCharts = enabledSubCharts.length > 0
  const mainRoundedClass = hasSubCharts ? "rounded-t-md" : "rounded-md"

  return (
    <ChartSyncProvider prices={prices} indicators={indicators} quote={quote}>
      <div className="mb-4">
        <CandlestickChart
          annotations={annotations}
          indicatorVisibility={indicatorVisibility}
          excludeIndicators={effectiveExcludes}
          chartType={chartType}
          height={mainChartHeight}
          hideTimeAxis={hasSubCharts}
          roundedClass={mainRoundedClass}
        />
        {enabledSubCharts.map((desc, idx) => (
          <SubChart
            key={desc.id}
            descriptorId={desc.id}
            roundedClass={idx === enabledSubCharts.length - 1 ? "rounded-b-md" : ""}
          />
        ))}
        <IndicatorCards descriptors={enabledCards} currency={currency} />
      </div>
    </ChartSyncProvider>
  )
}
