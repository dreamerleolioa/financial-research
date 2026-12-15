import type { ReactNode } from "react";
import type {
  AnalyzeResponse,
  TechnicalIndicators,
  TechnicalProfile,
  TechnicalProfileSignal,
} from "../lib/analysisTypes";
import { formatPrice, formatVolume } from "../lib/formatters";
import { formatDataMissingReason } from "../lib/presentationLabels";
import {
  BAR_COLUMNS,
  buildDataStatus,
  formatRecentBars,
  marketAnchors,
  buildIndicatorComparisonRows,
  buildIndicatorSourceRows,
  formatKdEvent,
  formatDonchianState,
  formatBollingerState,
  formatAverageVolumes,
  formatDailyOhlc,
  formatIndicatorNumber,
  formatMovingAverages,
  formatPercentile,
  formatSignedPercent,
  getAvailableSnapshotVolume,
  getMarketCurrentPrice,
  getPriceLimitLabel,
  getTechnicalIndicatorLabel,
} from "../lib/technicalIndicators";

const PRIMARY_LABELS: Record<string, string> = {
  ma_structure: "均線結構",
  support_resistance: "支撐壓力",
  volume_ratio: "量能參與",
  atr_risk: "支撐距離",
  macd_momentum: "MACD 動能",
  obv_trend: "OBV 趨勢",
};

const RISK_LABELS: Record<string, string> = {
  rsi_state: "RSI 過熱",
  bias_state: "BIAS 乖離",
  bollinger_state: "布林過熱",
  atr_state: "ATR 波動",
};

const SECONDARY_LABELS: Record<string, string> = {
  adx: "ADX",
  donchian: "唐奇安",
  mfi: "MFI",
  kd: "KD",
};

const TEMPORAL_LABELS: Record<string, string> = {
  ma20_slope: "MA20 斜率",
  ma60_slope: "MA60 斜率",
  macd_hist_trend: "MACD 動能變化（3日）",
};

const MISSING_FIELD_LABELS: Record<string, string> = {
  close: "收盤價",
  highs: "歷史最高價",
  lows: "歷史最低價",
  volumes: "歷史成交量",
  ma20: "20 日均線",
  ma60: "60 日均線",
  rsi14: "14 日相對強弱指標",
  volume_ratio: "量比",
  price_levels: "支撐壓力價格",
};

const SIGNAL_STATE_LABELS: Record<string, string> = {
  above_ma20: "站上 MA20",
  above_mid: "中軌上方",
  bearish: "偏空",
  bearish_alignment: "空頭排列",
  bearish_cross: "死亡交叉",
  bearish_flow: "資金偏弱",
  bearish_momentum: "空方動能",
  below_ma20: "跌破 MA20",
  below_mid: "中軌下方",
  breakdown: "跌破支撐",
  breakdown_down: "跌破下緣",
  breakout_up: "突破上緣",
  bullish: "偏多",
  bullish_alignment: "多頭排列",
  bullish_cross: "黃金交叉",
  bullish_flow: "資金偏多",
  bullish_momentum: "多方動能",
  bullish_fading: "多方動能收斂",
  contained: "風險可控",
  constructive: "結構正向",
  constructive_participation: "量能配合",
  extended: "乖離偏大",
  expanded_participation: "量能放大",
  extreme_extension: "乖離過大",
  extreme_overheated: "極度過熱",
  flat: "區間平坦",
  high: "高波動",
  high_bearish_cross: "高檔死亡交叉",
  low: "低波動",
  low_bullish_cross: "低檔黃金交叉",
  lower_half: "區間下半",
  medium: "中波動",
  missing: "資料不足",
  moderate: "支撐距離適中",
  near_lower: "接近下緣",
  near_resistance: "接近壓力",
  near_support: "接近支撐",
  near_upper: "接近上緣",
  neutral: "中性",
  negative_histogram: "動能柱偏空",
  normal: "正常",
  not_extended: "未明顯乖離",
  not_overheated: "未過熱",
  overheated: "過熱",
  overbought: "過熱",
  oversold: "低檔",
  positive_histogram: "動能柱偏多",
  accelerating_bullish: "多方動能擴張",
  accelerating_bearish: "空方動能擴張",
  bearish_recovering: "空方動能收斂",
  range_mid: "區間中段",
  strong: "趨勢明確",
  strong_bearish_trend: "強勢空方趨勢",
  strong_bullish_trend: "強勢多方趨勢",
  thin_participation: "量能偏低",
  unknown: "未知",
  upper_half: "區間上半",
  upper_overheated: "上緣過熱",
  weakening: "結構轉弱",
  wide_stop_distance: "停損距離偏寬",
};

function snapshotSymbol(snapshot: Record<string, unknown>): string | undefined {
  return typeof snapshot.symbol === "string" ? snapshot.symbol : undefined;
}

type MetricValue = number | null | undefined;

function hasNumber(value: unknown): value is number {
  return typeof value === "number" && Number.isFinite(value);
}

function directionClass(value: MetricValue): string {
  if (!hasNumber(value)) return "text-text-muted";
  if (value > 0) return "text-red-600 dark:text-rose-400";
  if (value < 0) return "text-emerald-600 dark:text-emerald-400";
  return "text-text-secondary";
}

function impactLabel(impact: number): string {
  if (impact > 0) return `+${impact}`;
  return `${impact}`;
}

function formatSignalState(state: string): string {
  return SIGNAL_STATE_LABELS[state] ?? "其他狀態";
}

function signalRows(signals: Record<string, TechnicalProfileSignal>, labels: Record<string, string>) {
  return Object.entries(signals).map(([key, signal]) => ({
    key,
    label: labels[key] ?? "其他技術訊號",
    signal,
  }));
}

function formatMissingFieldLabel(field: string): string {
  return MISSING_FIELD_LABELS[field] ?? "其他必要資料";
}

function TechnicalLayerSection({
  title,
  signals,
  labels,
}: {
  title: string;
  signals: Record<string, TechnicalProfileSignal>;
  labels: Record<string, string>;
}) {
  const rows = signalRows(signals, labels);
  if (rows.length === 0) return null;

  return (
    <section className="border-t border-border-subtle pt-4">
      <h4 className="mb-3 text-xs font-semibold text-text-muted">{title}</h4>
      <div className="grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
        {rows.map(({ key, label, signal }) => (
          <div key={key} className="min-w-0">
            <div className="mb-1 flex items-center justify-between gap-2">
              <p className="text-xs text-text-muted">{label}</p>
              <span className={`font-mono text-xs font-semibold ${directionClass(signal.impact)}`}>
                {impactLabel(signal.impact)}
              </span>
            </div>
            <p className="text-sm font-medium text-text-primary">{formatSignalState(signal.state)}</p>
          </div>
        ))}
      </div>
    </section>
  );
}

function profileCaveats(profile: TechnicalProfile, responseIsFinal: boolean | undefined): string[] {
  const dataQuality = profile.data_quality;
  const caveats = new Set<string>();
  if (responseIsFinal === false || dataQuality.is_final === false) {
    caveats.add("目前是盤中資料，分層摘要不是完整收盤判斷。");
  }
  if ((dataQuality.missing_fields ?? []).length > 0) {
    const missingLabels = Array.from(
      new Set((dataQuality.missing_fields ?? []).slice(0, 4).map(formatMissingFieldLabel)),
    );
    caveats.add(`資料不足：${missingLabels.join("、")}`);
  }
  if (dataQuality.ohlcv_aligned === false) {
    caveats.add("開盤、最高、最低與收盤價格不完整，支撐壓力不作主要計分。");
  }
  if (dataQuality.volume_aligned === false) {
    caveats.add("成交量序列不完整，量能與 OBV 相關判斷需保守。");
  }
  return Array.from(caveats);
}

function ProfileSummary({
  profile,
  responseIsFinal,
}: {
  profile: TechnicalProfile;
  responseIsFinal: boolean | undefined;
}) {
  const summary = profile.score_summary;
  const caveats = profileCaveats(profile, responseIsFinal);
  return (
    <section className="space-y-3">
      <div className="grid grid-cols-2 gap-x-6 gap-y-3 sm:grid-cols-4">
        <div>
          <p className="mb-1 text-xs text-text-muted">技術分</p>
          <p className="font-mono text-lg font-semibold text-text-primary">{summary.technical_score}</p>
        </div>
        <div>
          <p className="mb-1 text-xs text-text-muted">主要</p>
          <p className={`font-mono text-sm font-semibold ${directionClass(summary.primary_score)}`}>
            {impactLabel(summary.primary_score)}
          </p>
        </div>
        <div>
          <p className="mb-1 text-xs text-text-muted">風險</p>
          <p className={`font-mono text-sm font-semibold ${directionClass(summary.risk_filter_score)}`}>
            {impactLabel(summary.risk_filter_score)}
          </p>
        </div>
        <div>
          <p className="mb-1 text-xs text-text-muted">輔助</p>
          <p className={`font-mono text-sm font-semibold ${directionClass(summary.secondary_score)}`}>
            {impactLabel(summary.secondary_score)}
          </p>
        </div>
      </div>
      {profile.data_quality.data_date && (
        <div className="flex flex-wrap gap-2 text-xs">
          <span className="rounded-md border border-border-subtle px-2 py-1 text-text-muted">
            資料日 {profile.data_quality.data_date}
          </span>
        </div>
      )}
      {caveats.length > 0 && (
        <div className="rounded-md border border-amber-200 bg-amber-50 px-3 py-2 text-xs leading-relaxed text-amber-800 dark:border-amber-900 dark:bg-amber-950/30 dark:text-amber-300">
          {caveats.slice(0, 3).join("；")}
        </div>
      )}
    </section>
  );
}

function readableSourceValue(value: string) {
  return value.replace(/\b[a-z][a-z0-9]*(?:_[a-z0-9]+)+\b/gi, code =>
    code === "auto_adjust" ? "自動還原價格" : "其他資料狀態",
  );
}

function rawIndicatorRows(
  indicators: TechnicalIndicators,
  snapshot: Record<string, unknown>,
): Array<[key: string, label: string, value: string]> {
  const symbol = snapshotSymbol(snapshot);
  const obvWindow = indicators.obv_trend_mid_long_window;
  const price = (value: number | null | undefined) => formatPrice(value, symbol);
  const pricePair = (first: number | null | undefined, second: number | null | undefined, emptyLabel = "—") =>
    first != null || second != null ? `${price(first)} / ${price(second)}` : emptyLabel;
  const indicatorPair = (
    first: number | null | undefined,
    firstDigits: number,
    second: number | null | undefined,
    secondDigits = firstDigits,
    suffix = "",
    emptyLabel = "—",
  ) =>
    first != null || second != null
      ? `${formatIndicatorNumber(first, firstDigits)} / ${formatIndicatorNumber(second, secondDigits)}${suffix}`
      : emptyLabel;

  return [
    [
      "current_price",
      "現價",
      `${price(getMarketCurrentPrice(snapshot))}${
        snapshot.market_current_price_source === "twse_mis" ? "（TWSE MIS 即時）" : ""
      }`,
    ],
    ["day_ohlc", "行情開／高／低", formatDailyOhlc(snapshot, symbol)],
    ...buildIndicatorSourceRows(indicators, snapshot).map(([label, value]): [string, string, string] =>
      [label, label, readableSourceValue(value)]),
    ["volume", "成交量", formatVolume(getAvailableSnapshotVolume(snapshot, indicators))],
    ["average_volume", "20／60 日均成交量", formatAverageVolumes(indicators)],
    ["moving_averages", "均線 MA5/20/60", formatMovingAverages(indicators, symbol)],
    ["ma20_slope", "MA20 5日斜率", formatSignedPercent(indicators.ma20_slope_pct_5d, 3)],
    ["ma60_slope", "MA60 10日斜率", formatSignedPercent(indicators.ma60_slope_pct_10d, 3)],
    ["range_20d", "近20根指標日K最高/最低（含末根）", pricePair(indicators.high_20d, indicators.low_20d)],
    ["prior_range_20d", "前20個完整交易日最高/最低（突破基準）", pricePair(indicators.prior_high_20d, indicators.prior_low_20d)],
    ["range_60d", "60 日最高/最低", pricePair(indicators.high_60d, indicators.low_60d, "資料不足")],
    ["bollinger_position", "布林通道", formatBollingerState(indicators, getMarketCurrentPrice(snapshot))],
    ["macd_bias", "MACD 方向", getTechnicalIndicatorLabel("macd_bias", indicators.macd_bias)],
    [
      "macd_hist_trend",
      "MACD 動能變化（3日）",
      `${getTechnicalIndicatorLabel("macd_hist_trend", indicators.macd_hist_trend)}（3日淨變化／股價 ${formatSignedPercent(indicators.macd_hist_slope_pct_3d, 4)}）`,
    ],
    ["atr_percentile", "ATR% 60日分位", formatPercentile(indicators.atr_pct_percentile_60d)],
    [
      "bollinger_bandwidth_percentile",
      "布林帶寬 60日分位",
      formatPercentile(indicators.bollinger_bandwidth_percentile_60d),
    ],
    [
      "kd",
      "KD",
      `${getTechnicalIndicatorLabel("kd_zone", indicators.kd_zone)} / ${formatKdEvent(indicators)}（K/D ${formatIndicatorNumber(indicators.kd_k, 1)} / ${formatIndicatorNumber(indicators.kd_d, 1)}）`,
    ],
    [
      "adx",
      "ADX",
      `${getTechnicalIndicatorLabel("adx_trend_strength", indicators.adx_trend_strength)} / ${getTechnicalIndicatorLabel("adx_trend_direction", indicators.adx_trend_direction)}（${formatIndicatorNumber(indicators.adx, 1)}）`,
    ],
    [
      "obv",
      "OBV",
      `${getTechnicalIndicatorLabel("obv_signal", indicators.obv_signal)} / ${getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_20d)}`,
    ],
    [
      "obv_mid_long",
      "OBV 中長期",
      `${getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_mid_long, "資料不足")}${obvWindow && /^\d+d$/.test(obvWindow) ? `（${obvWindow}）` : ""}`,
    ],
    ["atr", "ATR / ATR%", indicatorPair(indicators.atr, 2, indicators.atr_pct, 2, "%")],
    [
      "mfi",
      "MFI",
      `${formatIndicatorNumber(indicators.mfi, 1)} / ${getTechnicalIndicatorLabel("mfi_signal", indicators.mfi_signal)}`,
    ],
    [
      "donchian",
      "唐奇安通道",
      `${formatDonchianState(indicators, getMarketCurrentPrice(snapshot))}（${formatIndicatorNumber(indicators.donchian_upper, 2)} / ${formatIndicatorNumber(indicators.donchian_lower, 2)}）`,
    ],
    [
      "bollinger_values",
      "布林上/中/下軌",
      `${formatIndicatorNumber(indicators.bollinger_upper, 2)} / ${formatIndicatorNumber(indicators.bollinger_mid, 2)} / ${formatIndicatorNumber(indicators.bollinger_lower, 2)}`,
    ],
    [
      "macd_values",
      "MACD 線/訊號/柱",
      `${formatIndicatorNumber(indicators.macd_line, 3)} / ${formatIndicatorNumber(indicators.macd_signal, 3)} / ${formatIndicatorNumber(indicators.macd_hist, 3)}`,
    ],
    ["macd_hist_pct", "MACD 柱體／原始快照價", formatSignedPercent(indicators.macd_hist_pct, 4)],
    ...buildIndicatorComparisonRows(indicators).map(([label, value]): [string, string, string] => [label, label, value]),
  ];
}

function RawIndicatorsGrid({
  indicators,
  snapshot,
  title = "完整指標值",
}: {
  indicators: TechnicalIndicators;
  snapshot: Record<string, unknown>;
  title?: string;
}) {
  const rows = rawIndicatorRows(indicators, snapshot);
  const priceLimitLabel = getPriceLimitLabel(snapshot);
  return (
    <section className="border-t border-border-subtle pt-4">
      <h4 className="mb-3 text-xs font-semibold text-text-muted">{title}</h4>
      <div className="grid grid-cols-1 gap-x-6 gap-y-3 sm:grid-cols-2 lg:grid-cols-3">
        {rows.map(([key, label, value]) => (
          <div key={key} className="min-w-0">
            <p className="mb-1 text-xs text-text-muted">{label}</p>
            {key === "current_price" && priceLimitLabel ? (
              <div className="flex flex-wrap items-center gap-2">
                <p className="break-words text-sm font-medium text-text-primary">{value}</p>
                <span
                  className={`inline-flex rounded-md px-2 py-0.5 text-xs font-semibold ${
                    priceLimitLabel === "漲停"
                      ? "bg-red-50 text-red-700 dark:bg-red-950/40 dark:text-red-300"
                      : "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/40 dark:text-emerald-300"
                  }`}
                >
                  {priceLimitLabel}
                </span>
              </div>
            ) : (
              <p className="break-words text-sm font-medium text-text-primary">{value}</p>
            )}
          </div>
        ))}
      </div>
    </section>
  );
}

function MissingRawIndicators({ title }: { title: string }) {
  return (
    <section className="border-t border-border-subtle pt-4">
      <h4 className="mb-3 text-xs font-semibold text-text-muted">{title}</h4>
      <div className="rounded-md border border-border-subtle px-3 py-2 text-sm text-text-muted">
        技術指標資料不足，請稍後更新。
      </div>
    </section>
  );
}

export function TechnicalProfileDisclosure({
  profile,
  responseIsFinal,
  className = "",
}: {
  profile: TechnicalProfile;
  responseIsFinal: boolean | undefined;
  className?: string;
}) {
  const summary = profile.score_summary;
  return (
    <details className={`group min-w-0 border-t border-border-subtle pt-4 tabular-nums ${className}`}>
      <summary className="flex cursor-pointer list-none items-center justify-between gap-3 rounded-lg border border-border-subtle bg-card-hover/70 px-3 py-3 text-left transition hover:border-accent hover:bg-accent-soft focus-visible:ring-2 focus-visible:ring-accent focus-visible:outline-none [&::-webkit-details-marker]:hidden">
        <div className="min-w-0">
          <h4 className="text-xs font-semibold text-text-muted">技術指標分層摘要</h4>
          <p className="mt-1 text-xs text-text-faint">
            技術分 {summary.technical_score} · 主要 {impactLabel(summary.primary_score)} · 風險{" "}
            {impactLabel(summary.risk_filter_score)} · 輔助 {impactLabel(summary.secondary_score)}
          </p>
        </div>
        <span className="inline-flex shrink-0 items-center rounded-md bg-accent px-2.5 py-1.5 text-xs font-medium text-accent-contrast transition group-open:hidden">
          查看分層
        </span>
        <span className="hidden shrink-0 items-center rounded-md border border-accent bg-card px-2.5 py-1.5 text-xs font-medium text-accent transition group-open:inline-flex">
          收起
        </span>
      </summary>
      <div className="mt-4 space-y-5">
        <ProfileSummary profile={profile} responseIsFinal={responseIsFinal} />
        <TechnicalLayerSection title="主要判斷" signals={profile.primary_score_inputs} labels={PRIMARY_LABELS} />
        <TechnicalLayerSection title="風險與過熱濾網" signals={profile.risk_overheat_filters} labels={RISK_LABELS} />
        <TechnicalLayerSection title="輔助證據" signals={profile.secondary_evidence} labels={SECONDARY_LABELS} />
        {profile.temporal_evidence && (
          <TechnicalLayerSection
            title="時序證據（目前不計分）"
            signals={profile.temporal_evidence}
            labels={TEMPORAL_LABELS}
          />
        )}
      </div>
    </details>
  );
}

type IndicatorProps = {
  result: AnalyzeResponse;
  snapshot: Record<string, unknown>;
  indicators: TechnicalIndicators;
};

function AnalysisPriceMap({ result, snapshot, indicators }: IndicatorProps) {
  const current = getMarketCurrentPrice(snapshot);
  const anchor = marketAnchors(result.phase1_observation, snapshot.symbol)[0];
  const levels = [
    { label: "前20日支撐", value: indicators.prior_low_20d },
    { label: "現價", value: current },
    { label: "MA20", value: indicators.ma20 },
    { label: "AVWAP", value: anchor?.value },
    { label: "前20日壓力", value: indicators.prior_high_20d },
  ].flatMap(({ label, value }) => typeof value === "number" && Number.isFinite(value) && value > 0 ? [{ label, value }] : []);
  levels.sort((a, b) => a.value - b.value);
  const min = levels[0]?.value;
  const max = levels.at(-1)?.value;
  // Nearby or equal prices need separate label rows at the same scale.
  const laneEnds: number[] = [];
  const ticks = min != null && max != null && max > min ? levels.map(level => {
    const left = 100 * (level.value - min) / (max - min);
    const available = laneEnds.findIndex(end => left - end >= 27);
    const lane = available < 0 ? laneEnds.length : available;
    laneEnds[lane] = left;
    return { ...level, left, lane };
  }) : [];
  return (
    <section aria-label="關鍵價位座標條" className="min-w-0 rounded-lg border border-border bg-surface-raised p-3">
      <h4 className="text-sm font-semibold">關鍵價位座標條</h4>
      {ticks.length > 0 && (
        <div aria-hidden="true" className="relative mx-8 mt-3 border-b-2 border-border" style={{ height: laneEnds.length * 17 + 5 }}>
          {ticks.map(({ label, left, lane }) => (
            <span key={label} className="absolute bottom-0 w-px bg-border" style={{ left: `${left}%`, height: lane * 17 + 4 }}>
              <span className="absolute bottom-full left-1/2 -translate-x-1/2 whitespace-nowrap bg-surface-raised px-1 text-[10px] text-text-secondary">{label}</span>
              <span className={`absolute -bottom-1 -left-1 size-2 rounded-full ${label === "現價" ? "bg-accent" : "bg-text-muted"}`} />
            </span>
          ))}
        </div>
      )}
      {levels.length ? (
        <dl className="mt-2 flex flex-wrap gap-x-5 gap-y-2 text-xs tabular-nums">
          {levels.map(({ label, value }) => (
            <div key={label}>
              <dt className={label === "現價" ? "font-semibold text-accent" : "text-text-secondary"}>{label}{label === "AVWAP" && `（${anchor.label}）`}</dt>
              <dd>{formatIndicatorNumber(value)} <span className="text-text-muted">距現價 {current == null ? "—" : formatSignedPercent((value / current - 1) * 100)}</span></dd>
            </div>
          ))}
        </dl>
      ) : <p className="mt-2 text-sm text-text-muted">尚無可用價位</p>}
    </section>
  );
}

const badgeColors = {
  neutral: "bg-badge-neutral-bg text-badge-neutral-text",
  up: "bg-red-50 text-red-700 dark:bg-rose-950/60 dark:text-rose-300",
  down: "bg-emerald-50 text-emerald-700 dark:bg-emerald-950/60 dark:text-emerald-300",
  warning: "bg-amber-50 text-amber-800 dark:bg-amber-950/60 dark:text-amber-300",
};

function Badge({ tone = "neutral", children }: { tone?: keyof typeof badgeColors; children: ReactNode }) {
  return (
    <span className={`inline-flex items-center rounded-full px-2 py-0.5 text-xs font-medium ${badgeColors[tone]}`}>
      {children}
    </span>
  );
}

function percent(value: MetricValue, digits = 2) {
  return hasNumber(value) ? `${value.toFixed(digits)}%` : "—";
}

function Change({ value, digits = 2, unit = "%" }: { value: MetricValue; digits?: number; unit?: string }) {
  return (
    <span className={directionClass(value)}>
      {hasNumber(value) ? `${value > 0 ? "+" : ""}${value.toFixed(digits)}${unit}` : "—"}
    </span>
  );
}

function flowUnit(unit: string | null | undefined) {
  if (unit === "lots") return "張";
  if (unit === "shares") return "股";
  return "單位未提供";
}

const netFormatter = new Intl.NumberFormat("zh-TW", { maximumFractionDigits: 0, signDisplay: "exceptZero" });

function NetAmount({ value, unit }: { value: MetricValue; unit?: string }) {
  if (!hasNumber(value)) return <span className="text-text-muted">—</span>;
  // Keep the direction of fractional lots that would otherwise round to zero.
  const amount = Math.abs(value) > 0 && Math.abs(value) < 0.5
    ? `${value > 0 ? "+" : ""}${formatVolume(value)}`
    : netFormatter.format(value);
  return <span className={directionClass(value)}>{amount}{unit && ` ${unit}`}</span>;
}

function SectionCard({ title, note, children }: {
  title: string; note?: ReactNode; children: ReactNode;
}) {
  return (
    <section className="flex min-w-0 flex-col gap-4 rounded-xl border border-border-subtle bg-surface/60 p-4">
      <div className="flex flex-wrap items-baseline justify-between gap-x-3 gap-y-1">
        <h4 className="text-sm font-semibold text-text-primary">{title}</h4>
        {note && <span className="text-xs text-text-muted">{note}</span>}
      </div>
      {children}
    </section>
  );
}

const metricStyles = {
  compact: "rounded-lg p-2.5 text-base",
  focus: "rounded-xl border border-border-subtle p-3 text-lg",
  detail: "rounded-lg p-3 text-lg sm:p-4 sm:text-xl",
};

function Metric({ label, value, children, size = "compact" }: {
  label: string; value: ReactNode; children?: ReactNode; size?: keyof typeof metricStyles;
}) {
  return (
    <div className={`min-w-0 bg-surface-raised ${metricStyles[size]}`}>
      <p className="text-xs text-text-muted">{label}</p>
      <div className="mt-1 flex flex-wrap items-center gap-x-2 gap-y-1 font-semibold tabular-nums text-text-primary">
        {value}
      </div>
      {children && (
        <div className={`flex flex-wrap items-center gap-x-3 gap-y-1 text-xs leading-relaxed text-text-secondary ${size === "detail" ? "mt-3" : "mt-1"}`}>
          {children}
        </div>
      )}
    </div>
  );
}

function RangeBar({ value }: { value: MetricValue }) {
  if (!hasNumber(value)) return null;
  const width = `${Math.min(100, Math.max(0, value))}%`;
  return (
    <div aria-hidden="true" className="h-1.5 min-w-12 flex-1 rounded-full bg-card-hover">
      <div className="h-full rounded-full bg-accent" style={{ width }} />
    </div>
  );
}

function MacdBadge({ trend }: { trend: TechnicalIndicators["macd_hist_trend"] }) {
  const tone = trend === "accelerating_bullish" ? "up" : trend === "accelerating_bearish" ? "down" : "neutral";
  return <Badge tone={tone}>{getTechnicalIndicatorLabel("macd_hist_trend", trend, "資料不足")}</Badge>;
}

function VolatilityRank({ value, label = "60 日分位" }: { value: MetricValue; label?: string }) {
  const high = hasNumber(value) && value >= 80;
  return (
    <span className={high ? "font-semibold text-amber-700 dark:text-amber-300" : ""}>
      {label} {percent(value, 1)}{high && " · 高波動"}
    </span>
  );
}

function FocusCards({ result, snapshot, indicators }: IndicatorProps) {
  const current = getMarketCurrentPrice(snapshot);
  const { ma20, bias20, range_position_60d_pct: position } = indicators;
  const gap = current != null && hasNumber(ma20) && ma20 > 0 ? current - ma20 : null;
  const flow = result.institutional_flow;
  const unit = flowUnit(flow?.unit);
  const holders = result.chip_stability_context;
  return (
    <section aria-label="一眼焦點" className="grid min-w-0 grid-cols-1 gap-3 sm:grid-cols-2 xl:grid-cols-4">
      <Metric size="focus" label="均線與乖離" value={
        <span className={directionClass(gap)}>{gap == null ? "MA20 待補" : gap >= 0 ? "站上 MA20" : "低於 MA20"}</span>
      }>
        <span>日 K BIAS20 <Change value={bias20} /></span>
        <span>MA20 {formatIndicatorNumber(ma20)}</span>
      </Metric>
      <Metric size="focus" label="60 日位階與攻防" value={<>{percent(position, 1)}<RangeBar value={position} /></>}>
        <span>日 K 距前 20 日支撐 <Change value={indicators.distance_to_prior_low_20d_pct} /></span>
        <span>距壓力 <Change value={indicators.distance_to_prior_high_20d_pct} /></span>
      </Metric>
      <Metric size="focus" label="動能與波動" value={
        <>
          <span><span className="text-xs font-medium text-text-secondary">RSI14</span> {formatIndicatorNumber(indicators.rsi14)}</span>
          <span className="sr-only">MACD 3 日動能</span>
          <MacdBadge trend={indicators.macd_hist_trend} />
        </>
      }>
        <span>ATR% {percent(indicators.atr_pct)}</span>
        <VolatilityRank value={indicators.atr_pct_percentile_60d} />
      </Metric>
      <Metric size="focus" label="三大法人與大戶焦點" value={
        <>
          <span className="text-xs font-medium text-text-secondary">外資近 1 日</span>
          <NetAmount value={flow?.foreign_net_1d} unit={unit} />
        </>
      }>
        <span>外資近 5 日 <NetAmount value={flow?.foreign_net_5d} unit={unit} /></span>
        <span>投信近 1 日 <NetAmount value={flow?.trust_net_1d} unit={unit} /></span>
        {hasNumber(holders?.thousand_lot_holder_ratio_delta_pp) && (
          <span>千張大戶週變動 <Change value={holders.thousand_lot_holder_ratio_delta_pp} unit=" pp" />
            {holders.status === "stale" && "（資料落後）"}
          </span>
        )}
      </Metric>
    </section>
  );
}

// The daily change belongs to the original snapshot, even when MIS supplies a newer price.
function snapshotChange(snapshot: Record<string, unknown>) {
  const { change_percent: change, current_price: price, previous_close: previous } = snapshot;
  if (hasNumber(change)) return change;
  return hasNumber(price) && price > 0 && hasNumber(previous) && previous > 0
    ? (price / previous - 1) * 100 : null;
}

function AvwapLevels({ observation, symbol, current }: {
  observation: AnalyzeResponse["phase1_observation"]; symbol: unknown; current: number | null;
}) {
  const anchors = marketAnchors(observation, symbol);
  const reason = observation?.missing_reason ?? observation?.data_quality.missing_reason;
  return (
    <div className="flex flex-wrap gap-x-4 gap-y-1 border-t border-border-subtle pt-3 text-xs text-text-secondary">
      <span className="font-medium">AVWAP {anchors.length > 0 && observation?.data_date}</span>
      {anchors.length ? anchors.map(anchor => (
        <span key={anchor.label}>
          {anchor.label} <strong className="text-text-primary">{formatIndicatorNumber(anchor.value)}</strong>
          {" "}<Change value={current == null ? null : (current / anchor.value - 1) * 100} />
          {anchor.estimated && "（日資料估算）"}
        </span>
      )) : <span className="text-text-muted">
        {formatDataMissingReason(reason, observation?.freshness === "stale" ? "AVWAP 快照已過期" : "資料未提供")}
      </span>}
    </div>
  );
}

function PriceStructure({ result, snapshot, indicators }: IndicatorProps) {
  const current = getMarketCurrentPrice(snapshot);
  const symbol = snapshotSymbol(snapshot);
  const limit = getPriceLimitLabel(snapshot);
  const averages = [
    { label: "MA5", value: indicators.ma5 },
    { label: "MA20", value: indicators.ma20, days: 5, slope: indicators.ma20_slope_pct_5d },
    { label: "MA60", value: indicators.ma60, days: 10, slope: indicators.ma60_slope_pct_10d },
  ];
  const { atr, range_position_60d_pct: position } = indicators;
  const levels = [
    { label: "前 20 日支撐", price: indicators.prior_low_20d },
    { label: "前 20 日壓力", price: indicators.prior_high_20d },
  ];
  return (
    <SectionCard title="價位結構與短／中波段位階" note={indicators.indicator_data_date && `日 K ${indicators.indicator_data_date}`}>
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1 text-xs text-text-muted">
        <span>現價 <strong className="text-xl font-semibold text-text-primary">{formatPrice(current, symbol)}</strong></span>
        {limit && <Badge tone={limit === "漲停" ? "up" : "down"}>{limit}</Badge>}
        <span>原始快照日漲跌 <Change value={snapshotChange(snapshot)} /></span>
        <span>開／高／低 {formatDailyOhlc(snapshot, symbol)}</span>
      </div>
      <div>
        <h5 className="mb-2 text-xs font-medium text-text-secondary">區間漲跌</h5>
        <div className="grid grid-cols-2 gap-2 sm:grid-cols-4">
          {([5, 10, 20, 60] as const).map(days => (
            <Metric key={days} label={`${days}日`} value={<Change value={indicators[`return_${days}d_pct`]} />} />
          ))}
        </div>
      </div>
      <div>
        <h5 className="mb-2 text-xs font-medium text-text-secondary">均線結構</h5>
        <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
          {averages.map(({ label, value, days, slope }) => (
            <Metric key={label} label={label} value={formatIndicatorNumber(value)}>
              <span>{current == null || !hasNumber(value) ? "無法比較" :
                value > current ? "高於現價" : value < current ? "低於現價" : "等於現價"}</span>
              {days && <span>{days} 日斜率 <Change value={slope} digits={3} /></span>}
            </Metric>
          ))}
        </div>
      </div>
      <div className="grid gap-3 text-xs text-text-secondary sm:grid-cols-2">
        {levels.map(({ label, price }) => {
          const distance = current != null && hasNumber(price) && price > 0 ? price - current : null;
          return (
            <div key={label} className="space-y-1">
              <div>{label} <strong className="text-sm text-text-primary">{formatIndicatorNumber(price)}</strong></div>
              <div>距現價 <Change value={distance != null && current != null ? distance / current * 100 : null} />
                {" / "}<Change value={distance != null && hasNumber(atr) && atr > 0 ? distance / atr : null} unit=" ATR" />
              </div>
            </div>
          );
        })}
      </div>
      <div className="space-y-1 text-xs text-text-secondary">
        <div className="flex flex-wrap items-center justify-between gap-2">
          <span>60 日低 {formatIndicatorNumber(indicators.low_60d)}</span>
          <span>60 日高 {formatIndicatorNumber(indicators.high_60d)}</span>
        </div>
        <div className="flex"><RangeBar value={position} /></div>
        <div className="flex flex-wrap gap-x-3 gap-y-1 text-text-muted">
          <span>日 K 位階 {percent(position, 1)}</span>
          <span>距高點 <Change value={indicators.distance_to_high_60d_pct} /></span>
          <span>日 K 距前 20 日支撐 {formatIndicatorNumber(indicators.distance_to_prior_low_20d_atr)} ATR</span>
        </div>
      </div>
      <AvwapLevels observation={result.phase1_observation} symbol={symbol} current={current} />
    </SectionCard>
  );
}

function Momentum({ indicators }: { indicators: TechnicalIndicators }) {
  const { rsi14, adx_trend_direction: direction, atr_pct_percentile_60d: atrRank } = indicators;
  const macdValues = [indicators.macd_line, indicators.macd_signal, indicators.macd_hist];
  return (
    <SectionCard title="動能與波動" note={indicators.indicator_data_date}>
      <div className="grid min-w-0 flex-1 gap-3 sm:grid-cols-2 sm:grid-rows-2">
        <Metric size="detail" label="RSI14" value={
          <>
            {formatIndicatorNumber(rsi14)}
            {hasNumber(rsi14) && <Badge tone={rsi14 >= 70 ? "warning" : "neutral"}>
              {rsi14 <= 30 ? "低檔" : rsi14 >= 70 ? "過熱" : "中性"}
            </Badge>}
          </>
        }>
          {hasNumber(rsi14) && <div className="mt-2 w-full">
            <div className="flex"><RangeBar value={rsi14} /></div>
            <div className="mt-2 flex justify-between text-text-muted"><span>低檔 ≤ 30</span><span>過熱 ≥ 70</span></div>
          </div>}
        </Metric>
        <Metric size="detail" label="MACD · 3 日動能" value={<MacdBadge trend={indicators.macd_hist_trend} />}>
          <dl className="w-full space-y-1">
            {["線", "訊號", "柱體"].map((label, index) => (
              <div key={label} className="flex flex-wrap justify-between gap-x-2">
                <dt>{label}</dt>
                <dd>{formatIndicatorNumber(macdValues[index], 3)}</dd>
              </div>
            ))}
          </dl>
          <span className="text-text-muted">動能截至 {indicators.macd_trend_data_date ?? "—"}</span>
        </Metric>
        <Metric size="detail" label="ADX" value={formatIndicatorNumber(indicators.adx)}>
          <Badge>{getTechnicalIndicatorLabel("adx_trend_strength", indicators.adx_trend_strength, "強度待補")}</Badge>
          <Badge tone={direction === "bullish" ? "up" : direction === "bearish" ? "down" : "neutral"}>
            {getTechnicalIndicatorLabel("adx_trend_direction", direction, "方向待補")}
          </Badge>
          <div className="mt-1 w-full border-t border-border-subtle pt-2">
            +DI {formatIndicatorNumber(indicators.dmi_plus)} / -DI {formatIndicatorNumber(indicators.dmi_minus)}
          </div>
        </Metric>
        <Metric size="detail" label="ATR14" value={formatIndicatorNumber(indicators.atr)}>
          <span className="w-full">ATR% {percent(indicators.atr_pct)}</span>
          <VolatilityRank value={atrRank} />
          <VolatilityRank value={indicators.bollinger_bandwidth_percentile_60d} label="布林帶寬 60 日分位" />
        </Metric>
      </div>
    </SectionCard>
  );
}

function InstitutionalTable({ flow }: { flow: AnalyzeResponse["institutional_flow"] }) {
  const actors = [
    { label: "外資", day: flow?.foreign_net_1d, week: flow?.foreign_net_5d, streak: flow?.foreign_consecutive_buy_days },
    { label: "投信", day: flow?.trust_net_1d, week: flow?.trust_net_5d, streak: flow?.trust_consecutive_buy_days },
    { label: "自營", day: flow?.dealer_net_1d, week: flow?.dealer_net_5d },
  ];
  if (!flow || !actors.some(({ day, week }) => hasNumber(day) || hasNumber(week))) {
    return <p className="text-sm text-text-muted">三大法人 · 資料未提供</p>;
  }
  return (
    <div className="space-y-2">
      <div className="flex flex-wrap items-center justify-between gap-1 text-xs">
        <h5 className="font-medium text-text-secondary">三大法人淨買賣超</h5>
        <span className="text-text-muted">{flowUnit(flow.unit)} · {flow.data_date ?? "資料日未提供"}</span>
      </div>
      <div className="overflow-x-auto rounded-lg bg-surface-raised">
        <table aria-label="三大法人淨買賣超" className="w-full whitespace-nowrap text-right text-xs tabular-nums">
          <thead className="text-text-muted">
            <tr>
              <th scope="col" className="px-1.5 py-2 text-left font-medium">期間</th>
              {actors.map(({ label }) => <th key={label} scope="col" className="px-1.5 py-2 font-medium">{label}</th>)}
            </tr>
          </thead>
          <tbody>
            {(["day", "week"] as const).map(period => (
              <tr key={period} className="border-t border-border-subtle">
                <th scope="row" className="px-1.5 py-2 text-left font-medium text-text-secondary">{period === "day" ? "近 1 日" : "近 5 日"}</th>
                {actors.map(actor => <td key={actor.label} className="px-1.5 py-2 font-semibold sm:text-sm">
                  <NetAmount value={actor[period]} />
                </td>)}
              </tr>
            ))}
          </tbody>
        </table>
      </div>
      <div className="flex flex-wrap items-center gap-2 text-xs text-text-muted">
        {actors.map(({ label, streak }) => hasNumber(streak) && streak > 0 && (
          <Badge key={label} tone="up">{label}連買 {streak} 日</Badge>
        ))}
        {(flow.consecutive_buy_days != null || flow.consecutive_sell_days != null) && (
          <span>合計連買 {flow.consecutive_buy_days ?? "—"} 日 / 連賣 {flow.consecutive_sell_days ?? "—"} 日</span>
        )}
      </div>
    </div>
  );
}

const marketVolatility: Record<string, string> = {
  stable: "波動平穩", normal: "波動正常", elevated: "波動升高", high: "高波動",
};
const relativeMissing: Record<string, string> = {
  benchmark_history_missing: "缺大盤歷史", insufficient_aligned_dates: "對齊交易日不足", invalid_window_prices: "區間價格無效",
};

function MarketEnvironment({ market }: { market: AnalyzeResponse["market_context"] }) {
  if (!market) return <p className="text-sm text-text-muted">大盤環境 · 資料未提供</p>;
  const above = market.above_ma20;
  const relative = market.relative_strength_20d_pct;
  return (
    <div className="space-y-2 border-t border-border-subtle pt-3 text-xs text-text-secondary">
      <div className="flex flex-wrap items-baseline justify-between gap-1">
        <h5 className="font-medium">大盤環境</h5>
        <span className="text-text-muted">{market.data_date ?? "資料日未提供"}{market.freshness === "stale" && "（資料落後）"}</span>
      </div>
      <div className="flex flex-wrap items-center gap-2">
        <strong className="text-sm text-text-primary">
          {market.index_symbol === "TAIEX" ? "TAIEX" : "大盤"} {formatIndicatorNumber(market.close)}
        </strong>
        <Badge tone={above == null ? "neutral" : above ? "up" : "down"}>
          {above == null ? "位階未提供" : above ? "站上 MA20" : "未高於 MA20"}
        </Badge>
        <span>MA20 {formatIndicatorNumber(market.ma20)}</span>
        <span>{marketVolatility[market.volatility_state ?? ""] ?? "波動未提供"}</span>
      </div>
      <div className="flex flex-wrap items-baseline gap-x-2">
        <span>個股近 20 日相對大盤</span>
        {hasNumber(relative) ? <>
          <strong className="text-sm"><Change value={relative} /></strong>
          {market.aligned_window_end && <span className="text-text-muted">截至 {market.aligned_window_end}</span>}
        </> : <span className="text-text-muted">{relativeMissing[market.relative_strength_missing_reason ?? ""] ?? "缺比較資料"}</span>}
      </div>
    </div>
  );
}

function ChipContext({ result }: { result: AnalyzeResponse }) {
  const { institutional_flow: flow, chip_stability_context: holders } = result;
  return (
    <SectionCard title="台股籌碼與大盤環境">
      <InstitutionalTable flow={flow} />
      <div className="grid gap-2 sm:grid-cols-2">
        <Metric label="融資餘額變化" value={<NetAmount value={flow?.margin_delta} unit={flowUnit(flow?.unit)} />}>
          <Change value={flow?.margin_balance_delta_pct} />
          <span className="text-text-muted">{flow?.data_date ?? "資料日未提供"}</span>
        </Metric>
        <Metric label="千張大戶持股" value={percent(holders?.thousand_lot_holder_ratio)}>
          <span>週變動 <Change value={holders?.thousand_lot_holder_ratio_delta_pp} unit=" pp" /></span>
          <span className="text-text-muted">{holders?.as_of_date ?? "資料日未提供"}{holders?.status === "stale" && "（資料落後）"}</span>
        </Metric>
      </div>
      <MarketEnvironment market={result.market_context} />
    </SectionCard>
  );
}

function Valuation({ result }: { result: AnalyzeResponse }) {
  const fundamentals = result.fundamental_data;
  const local = result.local_signals?.fundamental;
  const rank = fundamentals?.pe_percentile;
  return (
    <SectionCard title="基本面估值與資料邊界">
      <div className="grid grid-cols-1 gap-2 sm:grid-cols-3">
        <Metric size="detail" label="TTM EPS" value={formatIndicatorNumber(fundamentals?.ttm_eps)} />
        <Metric size="detail" label="PE" value={formatIndicatorNumber(fundamentals?.pe_current)} />
        <Metric size="detail" label="殖利率" value={percent(fundamentals?.dividend_yield)} />
      </div>
      <div className="space-y-2 text-xs text-text-secondary">
        <p>PE 歷史分位 <strong className="text-sm text-text-primary">{percent(rank)}</strong></p>
        {hasNumber(rank) && (
          <div className="flex items-center gap-2 text-text-muted">
            <span>0%</span><RangeBar value={rank} /><span>100%</span>
          </div>
        )}
      </div>
      {local?.revenue_status === "available" && local.revenue_ym && /^\d{4}-\d{2}$/.test(local.revenue_ym) &&
        (hasNumber(local.revenue_yoy_pct) || hasNumber(local.revenue_mom_pct)) && (
          <div className="flex flex-wrap items-baseline gap-x-4 gap-y-2 border-t border-border-subtle pt-3 text-sm text-text-secondary">
            <span>{local.revenue_ym} 月營收</span>
            <span>年增 <Change value={local.revenue_yoy_pct} /></span>
            <span>月增 <Change value={local.revenue_mom_pct} /></span>
          </div>
        )}
      <p className="mt-auto rounded-lg bg-card-hover/60 p-3 text-xs leading-relaxed text-text-muted">
        資料邊界：本資料包不含新聞、財報／法說日程、除權息與處置股公告。
      </p>
    </SectionCard>
  );
}

function volumeRatio(volume: number | null, average: MetricValue) {
  return volume != null && hasNumber(average) && average > 0 ? volume / average : null;
}

function ratioClass(ratio: MetricValue) {
  return hasNumber(ratio) && ratio >= 1.5 ? "text-amber-700 dark:text-amber-300 font-semibold" : "";
}

function VolumeRatio({ ratio }: { ratio: number | null }) {
  return <span className={ratioClass(ratio)}>{ratio == null ? "—" : `${ratio.toFixed(2)}x`}</span>;
}

function VolumeCard({ indicators, snapshot }: Pick<IndicatorProps, "indicators" | "snapshot">) {
  const volume = getAvailableSnapshotVolume(snapshot, indicators);
  const context = indicators.input_context;
  const state = context?.volume_state === "intraday_cumulative" ? "盤中累計" :
    context?.volume_state === "full_day" ? "全日" : "狀態未確認";
  const bars = formatRecentBars(indicators);
  // Keep the raw values aligned with the displayed window for threshold comparisons.
  const recent = indicators.recent_ohlcv?.slice(-bars.length);
  return (
    <SectionCard title="量能與近 10 日價量" note={context?.volume_data_date}>
      <div className="flex flex-wrap items-center gap-3 text-xs text-text-secondary">
        <span>成交量 <strong className="text-base text-text-primary">{volume == null ? "資料不足" : `${formatVolume(volume)} 股`}</strong></span>
        <Badge>{state}</Badge>
        <span>20／60 日均量 {formatAverageVolumes(indicators)} 股</span>
        <span>量／全日均量 <VolumeRatio ratio={volumeRatio(volume, indicators.avg_volume_20)} /> / <VolumeRatio ratio={volumeRatio(volume, indicators.avg_volume_60)} /></span>
        <Badge>OBV 20 日 {getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_20d)}</Badge>
        <Badge>OBV 中長期 {getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_mid_long)}</Badge>
      </div>
      {bars.length ? (
        <div className="min-w-0 max-w-full overflow-x-auto rounded-lg border border-border-subtle">
          <table aria-label="近 10 交易日價量序列" className="w-full whitespace-nowrap text-right text-xs leading-5 tabular-nums sm:text-sm">
            <thead className="bg-card-hover text-text-secondary">
              <tr>{BAR_COLUMNS.map(label => <th key={label} scope="col" className="px-3 py-2 font-medium first:text-left">{label}</th>)}</tr>
            </thead>
            <tbody>
              {bars.map((cells, index) => {
                const bar = recent?.[index];
                const change = bar?.change_pct;
                const changeClass = `${directionClass(change)} ${hasNumber(change) && Math.abs(change) >= 3 ? "font-semibold" : ""}`;
                return (
                  <tr key={index} className="border-t border-border-subtle hover:bg-card-hover/60">
                    {cells.map((cell, column) => {
                      const label = BAR_COLUMNS[column];
                      const color = label === "漲跌%" ? changeClass : label === "量/20均" ? ratioClass(bar?.volume_ratio_20) : "";
                      return <td key={label} className={`px-3 py-2 first:text-left ${color}`}>{cell}</td>;
                    })}
                  </tr>
                );
              })}
            </tbody>
          </table>
        </div>
      ) : <p className="text-xs text-text-muted">近 10 交易日價量序列：資料不足</p>}
    </SectionCard>
  );
}

function ObjectiveIndicators({ result, snapshot, indicators }: IndicatorProps) {
  return (
    <>
      <AnalysisPriceMap result={result} snapshot={snapshot} indicators={indicators} />
      <FocusCards result={result} snapshot={snapshot} indicators={indicators} />
      <div className="grid min-w-0 gap-4 xl:grid-cols-2">
        <PriceStructure result={result} snapshot={snapshot} indicators={indicators} />
        <Momentum indicators={indicators} />
        <ChipContext result={result} />
        <Valuation result={result} />
      </div>
      <VolumeCard indicators={indicators} snapshot={snapshot} />
      <details className="border-t border-border-subtle pt-3">
        <summary className="cursor-pointer rounded py-1 text-sm font-semibold text-accent">進階技術明細與資料核對</summary>
        <RawIndicatorsGrid indicators={indicators} snapshot={snapshot} />
      </details>
    </>
  );
}

export function TechnicalIndicatorsPanel({
  result,
  snapshot,
  actions,
  compact = false,
  className = "rounded-xl border border-border bg-card p-4 shadow-sm",
  showProfileDisclosure = true,
}: {
  result: AnalyzeResponse;
  snapshot: Record<string, unknown>;
  actions?: ReactNode;
  compact?: boolean;
  className?: string;
  showProfileDisclosure?: boolean;
}) {
  const indicators = result.technical_indicators ?? null;
  const profile = result.technical_profile ?? null;
  const priceLimitLabel = getPriceLimitLabel(snapshot);

  return (
    <article className={`min-w-0 tabular-nums [overflow-wrap:anywhere] ${className}`}>
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div className="min-w-0">
          <h3 className="text-xs font-semibold text-text-muted">技術指標摘要</h3>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-muted">
            {buildDataStatus(result, snapshot).split("｜").map(status => <span key={status}>{status}</span>)}
            {!indicators && priceLimitLabel && <Badge tone={priceLimitLabel === "漲停" ? "up" : "down"}>{priceLimitLabel}</Badge>}
          </div>
          {!result.is_final && <p className="mt-1 text-xs text-text-muted">{result.intraday_disclaimer || "盤中行情仍可能變動。"}</p>}
        </div>
        {actions}
      </div>

      {!profile && !indicators ? (
        <div className="rounded-md border border-border-subtle px-3 py-2 text-sm text-text-muted">
          技術指標資料不足，請稍後更新。
        </div>
      ) : (
        <div className={compact ? "space-y-4" : "space-y-5"}>
          {indicators ? (
            <ObjectiveIndicators result={result} snapshot={snapshot} indicators={indicators} />
          ) : (
            <MissingRawIndicators title="完整指標值" />
          )}
          {showProfileDisclosure && profile && (
            <TechnicalProfileDisclosure profile={profile} responseIsFinal={result.is_final} />
          )}
        </div>
      )}
    </article>
  );
}
