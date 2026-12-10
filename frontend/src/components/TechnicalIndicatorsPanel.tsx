import type { ReactNode } from "react";
import type {
  AnalyzeResponse,
  TechnicalIndicators,
  TechnicalProfile,
  TechnicalProfileSignal,
} from "../lib/analysisTypes";
import { formatPrice, formatVolume } from "../lib/formatters";
import {
  BAR_COLUMNS,
  buildDataStatus,
  buildMarketFacts,
  formatMarketContext,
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

function impactClass(impact: number): string {
  if (impact > 0) return "text-emerald-600 dark:text-emerald-300";
  if (impact < 0) return "text-red-600 dark:text-red-300";
  return "text-text-muted";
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
              <span className={`font-mono text-xs font-semibold ${impactClass(signal.impact)}`}>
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
          <p className={`font-mono text-sm font-semibold ${impactClass(summary.primary_score)}`}>
            {impactLabel(summary.primary_score)}
          </p>
        </div>
        <div>
          <p className="mb-1 text-xs text-text-muted">風險</p>
          <p className={`font-mono text-sm font-semibold ${impactClass(summary.risk_filter_score)}`}>
            {impactLabel(summary.risk_filter_score)}
          </p>
        </div>
        <div>
          <p className="mb-1 text-xs text-text-muted">輔助</p>
          <p className={`font-mono text-sm font-semibold ${impactClass(summary.secondary_score)}`}>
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

function rawIndicatorRows(
  indicators: TechnicalIndicators,
  snapshot: Record<string, unknown>,
): Array<[key: string, label: string, value: string]> {
  const symbol = snapshotSymbol(snapshot);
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
    ...buildIndicatorSourceRows(indicators, snapshot).map(([label, value]): [string, string, string] => [label, label, value]),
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
      `${getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_mid_long, "資料不足")}${indicators.obv_trend_mid_long_window ? `（${indicators.obv_trend_mid_long_window}）` : ""}`,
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
    <details className={`group border-t border-border-subtle pt-4 ${className}`}>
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

function AnalysisPriceMap({ result, snapshot, indicators }: {
  result: AnalyzeResponse; snapshot: Record<string, unknown>; indicators: TechnicalIndicators;
}) {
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

function FactSection({ title, rows, children }: {
  title: string; rows: ReadonlyArray<readonly [string, string]>; children?: ReactNode;
}) {
  return (
    <section className="min-w-0 border-t border-border-subtle pt-3">
      <h4 className="mb-2 text-sm font-semibold text-text-primary">{title}</h4>
      <dl className="space-y-2">
        {rows.map(([label, value]) => (
          <div key={label} className="grid min-w-0 gap-x-3 sm:grid-cols-[6rem_1fr]">
            <dt className="text-xs text-text-muted">{label}</dt>
            <dd className="min-w-0 break-words text-sm tabular-nums text-text-secondary">{value}</dd>
          </div>
        ))}
      </dl>
      {children}
    </section>
  );
}

function ObjectiveIndicators({ result, snapshot, indicators }: {
  result: AnalyzeResponse; snapshot: Record<string, unknown>; indicators: TechnicalIndicators;
}) {
  const facts = buildMarketFacts(result, snapshot, indicators);
  const bars = formatRecentBars(indicators);
  return (
    <>
      <AnalysisPriceMap result={result} snapshot={snapshot} indicators={indicators} />
      <div className="grid min-w-0 gap-5 xl:grid-cols-2">
        <FactSection title="價位結構與短／中波段位階" rows={facts.priceRows} />
        <FactSection title="動能與波動" rows={facts.momentum} />
        <FactSection title="量能與近 10 日價量" rows={facts.volumeRows}>
          {bars.length ? (
            <div className="mt-3 max-w-full overflow-x-auto">
              <table aria-label="近 10 交易日價量序列" className="w-full whitespace-nowrap text-right text-xs tabular-nums">
                <thead className="bg-card-hover text-text-muted">
                  <tr>{BAR_COLUMNS.map(label => <th key={label} scope="col" className="px-2 py-1.5 first:text-left">{label}</th>)}</tr>
                </thead>
                <tbody>{bars.map((cells, index) => (
                  <tr key={index} className="border-b border-border-subtle">{cells.map((cell, column) =>
                    <td key={column} className="px-2 py-1 first:text-left">{cell}</td>)}</tr>
                ))}</tbody>
              </table>
            </div>
          ) : <p className="mt-2 text-xs text-text-muted">近 10 交易日價量序列：資料不足</p>}
        </FactSection>
        <FactSection title="台股籌碼與大盤環境" rows={[...facts.chipRows, ["大盤環境", formatMarketContext(result.market_context)]]} />
        <FactSection title="基本面估值與資料邊界" rows={facts.valuation} />
      </div>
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
    <article className={className}>
      <div className="mb-3 flex flex-wrap items-start justify-between gap-3">
        <div>
          <h3 className="text-xs font-semibold text-text-muted">技術指標摘要</h3>
          <div className="mt-1 flex flex-wrap items-center gap-2 text-xs text-text-muted">
            <span>{buildDataStatus(result, snapshot)}</span>
            {priceLimitLabel && <span className="rounded bg-accent-soft px-2 py-0.5 font-semibold text-text-primary">{priceLimitLabel}</span>}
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
