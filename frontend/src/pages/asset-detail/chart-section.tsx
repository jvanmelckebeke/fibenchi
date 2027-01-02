import { PriceChart } from "@/components/chart/price-chart"
import { ChartSkeleton } from "@/components/chart/chart-skeleton"
import { IntradayChart } from "@/components/chart/intraday-chart"
import { useAssetWindow, useAnnotations } from "@/lib/queries"
import { useIntraday, useIntradaySubscription, useQuote } from "@/lib/quote-stream"
import type { AssetWindow } from "@/lib/asset-window"
import type { Placement } from "@/lib/indicator-registry"
import type { AssetType } from "@/lib/api"
import { FIRST_SESSION_UNSETTLED } from "@/lib/generated/backend-constants"
import type { ChartMode } from "./header"

export function ChartSection({
  symbol,
  assetWindow,
  indicatorVisibility,
  chartType,
  currency,
  assetType,
  mode,
}: {
  symbol: string
  assetWindow: AssetWindow
  indicatorVisibility: Record<string, Placement[]>
  chartType: "candle" | "line"
  currency?: string
  assetType?: AssetType
  mode: ChartMode
}) {
  if (mode === "live") {
    return <LiveChartSection symbol={symbol} />
  }
  return (
    <HistoricalChartSection
      symbol={symbol}
      assetWindow={assetWindow}
      indicatorVisibility={indicatorVisibility}
      chartType={chartType}
      currency={currency}
      assetType={assetType}
    />
  )
}

function LiveChartSection({ symbol }: { symbol: string }) {
  const upperSymbol = symbol.toUpperCase()
  useIntradaySubscription([upperSymbol])
  const intraday = useIntraday()
  const points = intraday[upperSymbol]
  const quote = useQuote(upperSymbol)
  const previousClose = quote?.previous_close ?? null

  if (!points || points.length === 0) {
    return <ChartSkeleton height={520} />
  }

  return (
    <div className="h-[520px] overflow-hidden rounded-md border border-border/50">
      <IntradayChart points={points} previousClose={previousClose} interactive />
    </div>
  )
}

function HistoricalChartSection({
  symbol,
  assetWindow,
  indicatorVisibility,
  chartType,
  currency,
  assetType,
}: {
  symbol: string
  assetWindow: AssetWindow
  indicatorVisibility: Record<string, Placement[]>
  chartType: "candle" | "line"
  currency?: string
  assetType?: AssetType
}) {
  const {
    prices,
    indicators,
    windowEmpty,
    isLoading: detailLoading,
    isFetching: detailFetching,
    error,
  } = useAssetWindow(symbol, assetWindow)
  const { data: annotations } = useAnnotations(symbol)
  const quote = useQuote(symbol.toUpperCase())

  if (detailLoading) {
    return <ChartSkeleton height={520} />
  }

  if (!prices?.length) {
    return (
      <div className="flex h-[520px] items-center justify-center text-muted-foreground">
        {error?.message.includes(FIRST_SESSION_UNSETTLED)
          ? `${FIRST_SESSION_UNSETTLED}.`
          : windowEmpty
            ? "No data in this window — try a wider range."
            : "No price data. Click Refresh to fetch."}
      </div>
    )
  }

  return (
    <div className="relative">
      {detailFetching && (
        <div className="absolute top-0 right-0 left-0 z-10 h-0.5 overflow-hidden rounded-t-md bg-primary/20">
          <div className="h-full w-1/3 animate-[slide_1s_ease-in-out_infinite] bg-primary" />
        </div>
      )}
      <PriceChart
        prices={prices}
        indicators={indicators ?? []}
        annotations={annotations ?? []}
        indicatorVisibility={indicatorVisibility}
        chartType={chartType}
        currency={currency}
        assetType={assetType}
        quote={quote}
      />
    </div>
  )
}
