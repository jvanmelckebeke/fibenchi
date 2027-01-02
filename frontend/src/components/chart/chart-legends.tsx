import { Fragment } from "react"
import {
  getOverlayDescriptors,
  getDescriptorById,
  resolveThresholdColor,
  type IndicatorDescriptor,
  type SeriesDescriptor,
} from "@/lib/indicator-registry"
import { formatCompactNumber } from "@/lib/format"
import { BEHIND_CLASS, indicatorDisplay } from "@/lib/indicator-display"
import { useChartLatest } from "./chart-sync-provider"

export interface LegendValues {
  o?: number
  h?: number
  l?: number
  c?: number
  vol?: number
  indicators: Record<string, number | undefined>
}

function seriesTextColor(s: SeriesDescriptor): string {
  return s.legendColor || s.color
}

function OverlayEntry({ descriptor, v }: { descriptor: IndicatorDescriptor; v: LegendValues }) {
  const hasData = descriptor.series.some((s) => v.indicators[s.field] !== undefined)
  if (!hasData) return null

  if (descriptor.series.length === 1) {
    const s = descriptor.series[0]
    const val = v.indicators[s.field]
    const color = seriesTextColor(s)
    return (
      <span>
        <span
          className="mr-1 inline-block h-0.5 w-2 align-middle"
          style={{ backgroundColor: color }}
        />
        {s.label}{" "}
        <span style={{ color }}>
          {val?.toFixed(descriptor.decimals)}
          {descriptor.suffix ?? ""}
        </span>
      </span>
    )
  }

  // Multi-series (e.g. Bollinger Bands) — show short label + all values
  const color = seriesTextColor(descriptor.series[0])
  return (
    <span style={{ color }}>
      {descriptor.shortLabel}{" "}
      {descriptor.series.map((s, i) => (
        <Fragment key={s.field}>
          {i > 0 && " / "}
          <span>
            {v.indicators[s.field]?.toFixed(descriptor.decimals)}
            {descriptor.suffix ?? ""}
          </span>
        </Fragment>
      ))}
    </span>
  )
}

function hasOHLC(
  v: LegendValues
): v is LegendValues & { o: number; h: number; l: number; c: number } {
  return v.o != null && v.h != null && v.l != null && v.c != null
}

export function Legend({ values, latest }: { values: LegendValues | null; latest: LegendValues }) {
  const v = values ?? latest
  const ohlc = hasOHLC(v)
  const changeColor = ohlc ? (v.c >= v.o ? "text-emerald-500" : "text-red-500") : ""

  const overlays = getOverlayDescriptors()

  return (
    <div className="flex flex-wrap items-center gap-x-3 gap-y-0.5 text-xs tabular-nums">
      {ohlc && (
        <>
          <span className="text-muted-foreground">
            O <span className={changeColor}>{v.o.toFixed(2)}</span>
          </span>
          <span className="text-muted-foreground">
            H <span className={changeColor}>{v.h.toFixed(2)}</span>
          </span>
          <span className="text-muted-foreground">
            L <span className={changeColor}>{v.l.toFixed(2)}</span>
          </span>
          <span className="text-muted-foreground">
            C <span className={changeColor}>{v.c.toFixed(2)}</span>
          </span>
          {v.vol != null && (
            <span className="text-muted-foreground">
              V <span className={changeColor}>{formatCompactNumber(v.vol)}</span>
            </span>
          )}
        </>
      )}
      {overlays.map((desc) => (
        <OverlayEntry key={desc.id} descriptor={desc} v={v} />
      ))}
    </div>
  )
}

export function SubChartLegend({
  descriptorId,
  values,
}: {
  descriptorId: string
  /** The day under the crosshair, or null to show the current values. */
  values: LegendValues | null
}) {
  const { quote, snapshot } = useChartLatest()
  const desc = getDescriptorById(descriptorId)
  if (!desc) return null

  return (
    <div className="flex items-center gap-x-3 text-xs tabular-nums">
      <span className="text-muted-foreground">{desc.label}</span>
      {desc.series.map((s) => {
        const current = values ? null : indicatorDisplay(s.field, desc, quote, snapshot)
        const val = current ? current.value : values?.indicators[s.field]
        if (val == null) {
          // A withheld value with a reason still says why.
          if (!current?.title) return null
          return (
            <span key={s.field} className="text-muted-foreground" title={current.title}>
              {s.label} {current.text}
            </span>
          )
        }

        const text = current?.text ?? `${val.toFixed(desc.decimals)}${desc.suffix ?? ""}`
        const behindClass = current?.behind ? BEHIND_CLASS : ""
        // Use threshold color (Tailwind class) if available, otherwise inline style
        const thresholdClass = resolveThresholdColor(s.thresholdColors, val)
        const color = seriesTextColor(s)

        if (thresholdClass) {
          return (
            <span
              key={s.field}
              className={`${thresholdClass} ${behindClass}`}
              title={current?.title}>
              {s.label} {text}
            </span>
          )
        }

        return (
          <span key={s.field} title={current?.title}>
            <span
              className="mr-1 inline-block h-0.5 w-2 align-middle"
              style={{ backgroundColor: color }}
            />
            {s.label}{" "}
            <span className={behindClass} style={{ color }}>
              {text}
            </span>
          </span>
        )
      })}
    </div>
  )
}
