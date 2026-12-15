import { memo, useEffect, useRef, useState } from "react";
import {
  CandlestickSeries, ColorType, createChart, HistogramSeries, LineSeries, LineStyle,
  type AutoscaleInfoProvider,
} from "lightweight-charts";
import type { LocalSignals } from "../../lib/analysisSchemas";
import type { Phase1Observation, PositionRiskPlan } from "../../lib/analysisTypes";
import type { DailyRadarPhase1AvwapContext } from "../../lib/dailyRadarTypes";

interface Props {
  symbol: string;
  bars?: readonly unknown[] | null;
  observation?: Phase1Observation | DailyRadarPhase1AvwapContext | null;
  localAvwap?: LocalSignals["avwap"];
  plan?: PositionRiskPlan | null;
  radarIndicators?: Record<string, unknown>;
}

const light = {
  text: "#475569", grid: "#e2e8f0", up: "#dc2626", down: "#059669", close: "#2563eb",
  ma20: "#0369a1", ma60: "#7c3aed", entryLow: "#0d9488", entryHigh: "#c026d3",
  support: "#0d9488", avwap: "#d97706", stop: "#e11d48", ceiling: "#ea580c",
};
const dark: typeof light = {
  text: "#cbd5e1", grid: "#334155", up: "#fb7185", down: "#34d399", close: "#93c5fd",
  ma20: "#38bdf8", ma60: "#c4b5fd", entryLow: "#2dd4bf", entryHigh: "#e879f9",
  support: "#2dd4bf", avwap: "#facc15", stop: "#fda4af", ceiling: "#fdba74",
};
const linePriority = { avwap: 0, support: 1, entryLow: 2, entryHigh: 3, ceiling: 4, stop: 5 };
type Level = { label: string; title: string; price: number; color: keyof typeof linePriority };
const legendMarkers: Record<Level["color"], string> = {
  entryLow: "h-2.5 w-2.5 rounded-full bg-teal-600 dark:bg-teal-400",
  entryHigh: "h-2.5 w-2.5 rounded-sm rotate-45 bg-fuchsia-600 dark:bg-fuchsia-400",
  support: "h-2 w-2 rounded-full bg-teal-600 dark:bg-teal-400",
  avwap: "h-2 w-2 rounded-full bg-amber-600 dark:bg-yellow-400",
  stop: "h-2 w-2 rounded-full bg-rose-600 dark:bg-rose-300",
  ceiling: "h-2 w-2 rounded-full bg-orange-600 dark:bg-orange-300",
};
type Bar = {
  time: string;
  close: number;
  range: { open: number | null; high: number; low: number } | null;
  volume: number | null;
};

function positive(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value) && value > 0;
}

// Replay snapshots are untyped. Keep one valid close per calendar day, in chart order.
function dailyBars(rows: Props["bars"]): Bar[] {
  const days = new Map<string, Bar>();
  for (const row of rows ?? []) {
    if (!row || typeof row !== "object") continue;
    const { date, close, open, high, low, volume } = row as Record<string, unknown>;
    if (typeof date !== "string" || !/^\d{4}-\d{2}-\d{2}$/.test(date) || !positive(close)) continue;
    const timestamp = Date.parse(date);
    if (!Number.isFinite(timestamp) || new Date(timestamp).toISOString().slice(0, 10) !== date) continue;
    const range = positive(high) && positive(low) && low <= close && high >= close
      ? { high, low, open: positive(open) && low <= open && open <= high ? open : null } : null;
    days.set(date, {
      time: date, close, range,
      volume: typeof volume === "number" && Number.isFinite(volume) && volume >= 0 ? volume : null,
    });
  }
  return [...days.values()].sort((a, b) => a.time.localeCompare(b.time));
}

function average(bars: Bar[], period: number) {
  let total = 0;
  return bars.flatMap(({ time, close }, index) => {
    total += close;
    if (index >= period) total -= bars[index - period].close;
    return index + 1 < period ? [] : [{ time, value: total / period }];
  });
}

function priceLevels({ plan, radarIndicators, symbol, observation, localAvwap }: Props) {
  const levels: Level[] = [];
  function add(label: string, price: unknown, color: Level["color"], title = label) {
    if (positive(price)) levels.push({ label, title, price, color });
  }
  add("觀察買區下緣", plan?.entry_low, "entryLow");
  add("觀察買區上緣", plan?.entry_high, "entryHigh");
  add("硬性停損", plan?.stop_loss_price, "stop");
  add("跳空勿追上限 +3.5%", plan?.chase_limit_price, "ceiling", "跳空勿追上限");
  add("支撐價", radarIndicators?.support_level, "support");
  add("壓力價", radarIndicators?.resistance_level, "ceiling");

  const quality = observation?.data_quality;
  const sameSymbol = observation?.symbol === symbol || (radarIndicators && observation?.symbol == null);
  const primary = observation?.freshness === "fresh" && sameSymbol
    && !observation.missing_reason && !quality?.missing_reason && !quality?.blocking ? observation.anchors : null;
  const local = localAvwap?.freshness === "fresh" ? localAvwap.anchors : null;
  for (const [key, label] of [
    ["swing_low_60d", "60 日低點"], ["breakout_20d", "20 日突破"], ["high_volume_60d", "60 日大量"],
  ]) {
    const anchor = [primary?.[key], local?.[key]].find(item => item?.available === true && positive(item.avwap));
    if (anchor) add(`${label} AVWAP`, anchor.avwap, "avwap");
  }
  return levels;
}

function mergedPriceLines(levels: Level[]) {
  // Keep legend order in the title, even when a later level sets the line style.
  const lines = new Map<string, Level>();
  for (const level of levels) {
    const key = level.price.toFixed(2);
    const previous = lines.get(key);
    if (!previous) {
      lines.set(key, level);
      continue;
    }
    const priority = linePriority[level.color] > linePriority[previous.color] ? level : previous;
    lines.set(key, { ...priority, title: `${previous.title} · ${level.title}` });
  }
  return [...lines.values()];
}

function buildChartData(props: Props) {
  const bars = dailyBars(props.bars);
  const ranges = bars.some(bar => bar.range);
  const candles = bars.some(bar => bar.range?.open != null);
  const volume = ranges && bars.some(bar => bar.volume != null);
  const averages = ([20, 60] as const).map(period => {
    const color = `ma${period}` as const;
    const points = average(bars, period);
    const last = points.at(-1)?.value ?? props.radarIndicators?.[color];
    return { label: `MA${period}`, color, points, last: positive(last) ? last : null };
  });
  return { bars, ranges, candles, volume, averages, levels: priceLevels(props) };
}

type ChartData = ReturnType<typeof buildChartData>;

function PricePlot({ data }: { data: ChartData }) {
  const container = useRef<HTMLDivElement>(null);
  const [hoveredDate, setHoveredDate] = useState<string>();
  const selected = data.bars.find(bar => bar.time === hoveredDate) ?? data.bars.at(-1);

  useEffect(() => {
    const host = container.current;
    if (!host) return;
    const { bars, ranges, candles, volume, averages, levels } = data;
    const root = document.documentElement;
    const chart = createChart(host, {
      width: host.clientWidth, height: 300,
      layout: { background: { type: ColorType.Solid, color: "transparent" }, attributionLogo: false, fontSize: 11 },
      rightPriceScale: { scaleMargins: { top: 0.08, bottom: volume ? 0.24 : 0.08 } },
      timeScale: { minBarSpacing: 0.5, lockVisibleTimeRangeOnResize: true },
      handleScroll: { vertTouchDrag: false },
    });
    // Price lines do not participate in the default scale. Keep stops and ceilings in view.
    const autoscaleInfoProvider: AutoscaleInfoProvider = original => {
      const info = original();
      if (info?.priceRange) {
        for (const { price } of levels) {
          info.priceRange.minValue = Math.min(info.priceRange.minValue, price);
          info.priceRange.maxValue = Math.max(info.priceRange.maxValue, price);
        }
      }
      return info;
    };
    const base = { autoscaleInfoProvider, priceLineVisible: false };
    const daily = candles ? chart.addSeries(CandlestickSeries, { ...base, borderVisible: false }) : null;
    daily?.setData(bars.map(({ time, range, close }) => range?.open != null
      ? { time, open: range.open, high: range.high, low: range.low, close } : { time }));
    const closes = !candles ? chart.addSeries(LineSeries, { ...base, lineWidth: 2 }) : null;
    closes?.setData(bars.map(({ time, close }) => ({ time, value: close })));
    const prices = daily ?? closes!;
    // A missing open cannot form a candle. Mark only the prices we actually have.
    const partial = bars.filter(bar => bar.range?.open == null);
    const markers = (["high", "low", "close"] as const).flatMap(field => {
      if (!ranges || (field === "close" && !candles)) return [];
      const points = partial.flatMap(({ time, range, close }) => {
        const value = field === "close" ? close : range?.[field];
        return value == null ? [] : [{ time, value }];
      });
      if (!points.length) return [];
      const series = chart.addSeries(LineSeries, {
        lineVisible: false, pointMarkersVisible: true, lastValueVisible: false, priceLineVisible: false,
      });
      series.setData(points);
      return [series];
    });
    const histogram = volume ? chart.addSeries(HistogramSeries, {
      priceFormat: { type: "volume" }, priceScaleId: "volume", lastValueVisible: false, priceLineVisible: false,
    }) : null;
    histogram?.priceScale().applyOptions({ scaleMargins: { top: 0.81, bottom: 0 } });
    const curves = averages.filter(ma => ma.points.length).map(({ points, color }) => {
      const series = chart.addSeries(LineSeries, {
        lineWidth: 2, priceLineVisible: false, lastValueVisible: false, pointMarkersVisible: points.length === 1,
      });
      series.setData(points);
      return { series, color };
    });
    const lines = mergedPriceLines(levels).map(({ price, color, title }) => ({
      line: prices.createPriceLine({
        price, title, axisLabelVisible: true, lineWidth: 1,
        lineStyle: color === "avwap" ? LineStyle.Dotted
          : color === "entryHigh" ? LineStyle.LargeDashed : LineStyle.Dashed,
      }),
      color,
    }));

    function applyTheme() {
      const palette = root.classList.contains("dark") ? dark : light;
      const gridLine = { color: palette.grid };
      chart.applyOptions({
        layout: { textColor: palette.text }, grid: { vertLines: gridLine, horzLines: gridLine },
        rightPriceScale: { borderColor: palette.grid }, timeScale: { borderColor: palette.grid },
      });
      daily?.applyOptions({
        upColor: palette.up, wickUpColor: palette.up, downColor: palette.down, wickDownColor: palette.down,
      });
      closes?.applyOptions({ color: palette.close });
      for (const marker of markers) marker.applyOptions({ color: palette.close });
      histogram?.setData(bars.flatMap(({ time, volume, close, range }) => {
        if (volume == null) return [];
        const color = range?.open == null ? palette.text : close >= range.open ? palette.up : palette.down;
        return [{ time, value: volume, color: color + "99" }];
      }));
      for (const { series, color } of curves) series.applyOptions({ color: palette[color] });
      for (const { line, color } of lines) line.applyOptions({ color: palette[color] });
    }
    applyTheme();
    chart.timeScale().fitContent();
    chart.subscribeCrosshairMove(({ time }) => setHoveredDate(typeof time === "string" ? time : undefined));
    const themeObserver = new MutationObserver(applyTheme);
    themeObserver.observe(root, { attributes: true, attributeFilter: ["class"] });
    const sizeObserver = new ResizeObserver(([entry]) => {
      const width = Math.floor(entry.contentRect.width);
      if (width > 0) chart.applyOptions({ width });
    });
    sizeObserver.observe(host);
    return () => {
      sizeObserver.disconnect();
      themeObserver.disconnect();
      chart.remove();
    };
  }, [data]);

  return (
    <>
      <p className="mt-2 flex flex-wrap gap-x-3 text-xs tabular-nums text-text-secondary">
        <span>{selected?.time}</span>
        {selected?.range && (
          <>
            <span>開 {selected.range.open ?? "—"}</span>
            <span>高 {selected.range.high}</span>
            <span>低 {selected.range.low}</span>
          </>
        )}
        <span>收 {selected?.close}</span>
        {data.volume && <span>量 {selected?.volume?.toLocaleString() ?? "—"}</span>}
      </p>
      <div ref={container} className="mt-1 h-[300px] w-full min-w-0 overflow-hidden" aria-hidden="true" />
    </>
  );
}

export const StockStructureChart = memo(function StockStructureChart(props: Props) {
  const data = buildChartData(props);
  const { bars, ranges, candles, volume, averages, levels } = data;
  const enough = bars.length >= 2;
  const title = candles ? "日 K" : ranges ? "每日高低與收盤價" : "歷史收盤價";
  return (
    <figure data-testid="stock-structure-chart" className="w-full min-w-0 overflow-hidden rounded-xl border border-border bg-card p-3 sm:p-4">
      <figcaption className="text-sm font-semibold text-text-primary">
        {enough ? title + (volume ? " 與成交量" : "") : "日線序列不足，以下為關鍵價位參考"}
      </figcaption>
      {enough && !ranges && props.radarIndicators && (
        <p className="mt-1 text-xs text-text-muted">雷達快照為歷史收盤序列（完整日 K 與量能請至單股完整分析查看）</p>
      )}
      {enough && ranges && bars.some(bar => bar.range?.open == null) && (
        <p className="mt-1 text-xs text-text-muted">日 K 資料不完整的日期僅標出已知價格。</p>
      )}
      {enough && <PricePlot data={data} />}
      <ul className="mt-2 flex flex-wrap gap-1.5 text-xs tabular-nums text-text-secondary">
        {averages.map(({ label, color, last }) => last != null && (
          <li key={label} className="rounded-md bg-card-hover px-2 py-1">
            <span className={color === "ma20" ? "text-sky-700 dark:text-sky-400" : "text-violet-700 dark:text-violet-300"}>{label}</span>
            {" "}{Number(last.toFixed(2))}
          </li>
        ))}
        {levels.map(({ label, price, color }) => (
          <li key={label} className="flex max-w-full flex-wrap items-center gap-x-1.5 rounded-md bg-card-hover px-2 py-1">
            <span className={legendMarkers[color]} />
            {label} <strong className="font-semibold text-text-primary">{price}</strong>
          </li>
        ))}
      </ul>
      {enough && (
        <p className="mt-2 text-[11px] text-text-muted">
          <a href="https://www.tradingview.com/" tabIndex={-1} target="_blank" rel="noopener noreferrer">
            TradingView Lightweight Charts™ © 2026 TradingView, Inc.
          </a>
        </p>
      )}
    </figure>
  );
});
