import type { AnalyzeResponse, Phase1Observation, TechnicalIndicators } from "./analysisTypes";
import { formatDataMissingReason } from "./presentationLabels";
import { formatPrice, formatVolume } from "./formatters";

export type TechnicalIndicatorsCopyPayload = Pick<
  AnalyzeResponse,
  "symbol_name" | "technical_indicators" | "is_final" | "institutional_flow" | "market_context" | "fundamental_data" | "phase1_observation" | "chip_stability_context" | "local_signals"
>;

export const COPY_STATUS_RESET_MS = 1800;

const BOLLINGER_POSITION_LABEL: Record<string, { label: string }> = {
  near_upper: { label: "接近上軌" },
  above_mid: { label: "中軌上方" },
  below_mid: { label: "中軌下方" },
  near_lower: { label: "接近下軌" },
  flat: { label: "通道平坦" },
};

const MACD_BIAS_LABEL: Record<string, { label: string }> = {
  bullish: { label: "多方動能" },
  bearish: { label: "空方動能" },
  neutral: { label: "中性" },
};

const KD_SIGNAL_LABEL: Record<string, { label: string }> = {
  bullish_cross: { label: "黃金交叉" },
  bearish_cross: { label: "死亡交叉" },
  neutral: { label: "中性" },
};

const KD_ZONE_LABEL: Record<string, { label: string }> = {
  oversold: { label: "低檔區" },
  overbought: { label: "高檔區" },
  neutral: { label: "中性區" },
};

const ADX_STRENGTH_LABEL: Record<string, { label: string }> = {
  strong: { label: "趨勢明確" },
  neutral: { label: "趨勢中等" },
  weak: { label: "趨勢偏弱" },
};

const ADX_DIRECTION_LABEL: Record<string, { label: string }> = {
  bullish: { label: "多方趨勢" },
  bearish: { label: "空方趨勢" },
  neutral: { label: "中性" },
};

const OBV_SIGNAL_LABEL: Record<string, { label: string }> = {
  price_volume_confirm: { label: "量價確認" },
  bearish_divergence: { label: "量價背離" },
  bullish_divergence: { label: "低檔承接" },
  price_volume_weak: { label: "量價轉弱" },
  neutral: { label: "中性" },
};

const OBV_TREND_LABEL: Record<string, { label: string }> = {
  rising: { label: "上升" },
  falling: { label: "下降" },
  flat: { label: "盤整" },
};

const VOLATILITY_LEVEL_LABEL: Record<string, { label: string }> = {
  high: { label: "高波動" },
  medium: { label: "中波動" },
  low: { label: "低波動" },
  unknown: { label: "未知" },
};

const MACD_HIST_TREND_LABEL: Record<string, { label: string }> = {
  accelerating_bullish: { label: "多方動能擴張" },
  bullish_fading: { label: "多方動能收斂" },
  accelerating_bearish: { label: "空方動能擴張" },
  bearish_recovering: { label: "空方動能收斂" },
  flat: { label: "動能持平" },
  missing: { label: "資料不足" },
};

const MFI_SIGNAL_LABEL: Record<string, { label: string }> = {
  overbought: { label: "資金過熱" },
  oversold: { label: "資金低檔" },
  bullish_flow: { label: "資金偏多" },
  bearish_flow: { label: "資金偏弱" },
  neutral: { label: "中性" },
};

const DONCHIAN_POSITION_LABEL: Record<string, { label: string }> = {
  breakout_up: { label: "突破上緣" },
  breakdown_down: { label: "跌破下緣" },
  near_upper: { label: "接近上緣" },
  near_lower: { label: "接近下緣" },
  upper_half: { label: "區間上半" },
  lower_half: { label: "區間下半" },
  flat: { label: "區間平坦" },
};

const TECHNICAL_LABELS = {
  bollinger_position: BOLLINGER_POSITION_LABEL,
  macd_bias: MACD_BIAS_LABEL,
  kd_signal: KD_SIGNAL_LABEL,
  kd_zone: KD_ZONE_LABEL,
  adx_trend_strength: ADX_STRENGTH_LABEL,
  adx_trend_direction: ADX_DIRECTION_LABEL,
  obv_signal: OBV_SIGNAL_LABEL,
  obv_trend: OBV_TREND_LABEL,
  volatility_level: VOLATILITY_LEVEL_LABEL,
  macd_hist_trend: MACD_HIST_TREND_LABEL,
  mfi_signal: MFI_SIGNAL_LABEL,
  donchian_position: DONCHIAN_POSITION_LABEL,
} as const;

export type TechnicalLabelKind = keyof typeof TECHNICAL_LABELS;

export function formatIndicatorNumber(value: number | null | undefined, digits = 2): string {
  if (value == null || Number.isNaN(value)) return "—";
  return value.toFixed(digits);
}

export function formatSignedPercent(value: number | null | undefined, digits = 2): string {
  if (value == null || Number.isNaN(value)) return "資料不足";
  return `${value > 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

export function buildIndicatorComparisonRows(indicators: TechnicalIndicators): Array<[string, string]> {
  const signed = (value: number | null | undefined, digits: number) =>
    value == null || !Number.isFinite(value)
      ? "資料不足"
      : `${value > 0 ? "+" : ""}${value.toLocaleString("en-US", { minimumFractionDigits: digits, maximumFractionDigits: digits })}`;
  return [
    ["指標資料日／前一交易日", `${indicators.indicator_data_date ?? "資料不足"} / ${indicators.indicator_previous_date ?? "資料不足"}`],
    ["MACD 前一交易日柱體（同序列）", formatIndicatorNumber(indicators.macd_hist_previous, 3)],
    ["MACD 柱體單日增減", signed(indicators.macd_hist_change_1d, 3)],
    ["MACD 三日分類資料日", indicators.macd_trend_data_date ?? "資料不足"],
    ["MACD 三交易日前資料日", indicators.macd_trend_previous_date ?? "資料不足"],
    ["MACD 三日比較末柱（完整日K）", formatIndicatorNumber(indicators.macd_trend_hist, 3)],
    ["MACD 三交易日前柱體（同序列）", formatIndicatorNumber(indicators.macd_hist_3d_previous, 3)],
    ["MACD 三日淨變化", signed(indicators.macd_hist_change_3d, 3)],
    ["MACD 三日正規化分母（比較末日收盤價）", formatIndicatorNumber(indicators.macd_trend_price, 2)],
    ["MACD 比較說明", `三日分類不代表每天同向變化；${indicators.input_context?.indicator_mode === "completed_daily" && indicators.input_context.indicator_close_confirmed === true
      ? `MACD 僅使用截至 ${indicators.indicator_data_date ?? "未確認日期"} 的完整日K，${indicators.macd_hist_change_1d != null ? `單日增減 ${signed(indicators.macd_hist_change_1d, 3)} 已收盤確認。` : "單日增減資料不足。"}`
      : indicators.input_context?.indicator_mode === "intraday_estimate"
        ? "單日增減為盤中暫估，尚未收盤確認；三日分類另使用完整日K。"
        : "單日增減收盤狀態未確認。"} 另外取得的即時行情未納入 MACD 重算。`],
    ["OBV 起算日（首筆歸零）", indicators.obv_start_date ?? "資料不足"],
    ["OBV 前一交易日累積值（同序列）", signed(indicators.obv_previous, 0)],
    ["OBV 單日增減（同序列）", signed(indicators.obv_change_1d, 0)],
    ["OBV 訊號比較起日", indicators.obv_window_previous_date ?? "資料不足"],
    ["OBV 比較起日收盤價", formatIndicatorNumber(indicators.obv_window_previous_close, 2)],
    ["OBV 比較末日收盤／盤中價", formatIndicatorNumber(indicators.obv_window_close, 2)],
    ["OBV 比較窗價格淨變化", formatSignedPercent(indicators.obv_window_price_change_pct)],
    ["OBV 比較起日累積值（同序列）", signed(indicators.obv_window_previous, 0)],
    ["OBV 比較窗淨變化", signed(indicators.obv_window_change, 0)],
    ["OBV 比較說明", "累積值隨歷史起點與重算而變，請使用同序列增減，勿跨摘要相減。"],
  ];
}

export function formatPercentile(value: number | null | undefined): string {
  if (value == null || Number.isNaN(value)) return "資料不足";
  return `${value.toFixed(1)} 百分位`;
}

export function getTechnicalIndicatorLabel(
  kind: TechnicalLabelKind,
  value: string | null | undefined,
  emptyLabel = "—",
): string {
  if (!value) return emptyLabel;
  return TECHNICAL_LABELS[kind][value]?.label ?? "其他狀態";
}

export function getAnalyzeSymbolName(
  result: Pick<AnalyzeResponse, "symbol_name"> | null,
  snapshot: Record<string, unknown>,
): string | null {
  if (typeof result?.symbol_name === "string" && result.symbol_name.trim()) return result.symbol_name.trim();
  if (typeof snapshot.name === "string" && snapshot.name.trim()) return snapshot.name.trim();
  return null;
}

export function formatMovingAverages(indicators: TechnicalIndicators, _snapshotSymbol?: string): string {
  return indicators.ma5 != null || indicators.ma20 != null || indicators.ma60 != null
    ? `${formatIndicatorNumber(indicators.ma5, 2)} / ${formatIndicatorNumber(indicators.ma20, 2)} / ${formatIndicatorNumber(indicators.ma60, 2)}`
    : "—";
}

export function formatDailyOhlc(snapshot: Record<string, unknown>, snapshotSymbol?: string): string {
  const prefix = snapshot.market_current_price_source === "twse_mis" ? "market_" : "";
  const prices = ["day_open", "day_high", "day_low"].map((field) => {
    const key = prefix + field;
    const value = snapshot[key];
    return typeof value === "number" && Number.isFinite(value) && value > 0 ? value : null;
  });

  return prices.some((value) => value != null)
    ? prices.map((value) => formatPrice(value, snapshotSymbol)).join(" / ")
    : "—";
}

export function getAvailableSnapshotVolume(
  snapshot: Record<string, unknown>,
  indicators?: TechnicalIndicators | null,
): number | null {
  const context = indicators?.input_context;
  const sources = [snapshot.volume_source, context?.volume_source];
  if (sources.includes("unavailable") || context?.volume_status === "unavailable") return null;
  if (!sources.some(source => source === "realtime" || source === "history_fallback")) return null;
  const volume = snapshot.volume;
  return typeof volume === "number" && Number.isFinite(volume) && volume >= 0 ? volume : null;
}

export function formatAverageVolumes(indicators: TechnicalIndicators): string {
  const volumes = [indicators.avg_volume_20, indicators.avg_volume_60];
  const hasVolume = volumes.some((value) => typeof value === "number" && Number.isFinite(value));
  return hasVolume ? volumes.map((value) => formatVolume(value)).join(" / ") : "資料不足";
}

export function getPriceLimitLabel(snapshot: Record<string, unknown>): "漲停" | "跌停" | null {
  if (snapshot.price_limit_status === "limit_up") return "漲停";
  if (snapshot.price_limit_status === "limit_down") return "跌停";
  return null;
}

export function getMarketCurrentPrice(snapshot: Record<string, unknown>): number | null {
  const marketPrice = snapshot.market_current_price;
  if (typeof marketPrice === "number" && Number.isFinite(marketPrice) && marketPrice > 0) {
    return marketPrice;
  }
  const snapshotPrice = snapshot.current_price;
  return typeof snapshotPrice === "number" && Number.isFinite(snapshotPrice) && snapshotPrice > 0
    ? snapshotPrice
    : null;
}

type FactRow = readonly [label: string, value: string];
type OptionalNumber = number | null | undefined;

const DATA_BOUNDARY = "本資料包不含新聞、財報／法說日程、除權息與處置股公告。";
export const BAR_COLUMNS = ["日期", "開", "高", "低", "收", "漲跌%", "量/20均"];
const AVWAP_ANCHORS = [
  ["breakout_20d", "20日突破"], ["swing_low_60d", "60日低點"], ["high_volume_60d", "60日大量"],
] as const;

export function marketAnchors(observation: Phase1Observation | null | undefined, symbol: unknown) {
  if (!observation || observation.symbol !== symbol || observation.freshness !== "fresh" ||
      observation.missing_reason || observation.data_quality.missing_reason || observation.data_quality.blocking) return [];
  return AVWAP_ANCHORS.flatMap(([key, label]) => {
    const anchor = observation.anchors[key];
    const value = anchor?.avwap;
    return anchor?.available !== false && typeof value === "number" && Number.isFinite(value) && value > 0
      ? [{ label, value, estimated: anchor.estimated === true || observation.data_quality.estimated === true }] : [];
  });
}

function percent(value: OptionalNumber, signed = false, digits = 2) {
  return value == null ? "—" : `${signed && value > 0 ? "+" : ""}${value.toFixed(digits)}%`;
}

export function formatRecentBars(indicators: TechnicalIndicators): string[][] {
  return (indicators.recent_ohlcv ?? []).slice(-10).map(bar => [
    bar.date ?? "—", formatIndicatorNumber(bar.open), formatIndicatorNumber(bar.high),
    formatIndicatorNumber(bar.low), formatIndicatorNumber(bar.close), percent(bar.change_pct, true),
    bar.volume_ratio_20 == null ? "—" : `${bar.volume_ratio_20.toFixed(2)}x`,
  ]);
}

function flowUnit(unit: string | null | undefined) {
  return unit === "lots" ? "張" : unit === "shares" ? "股" : unit;
}

function hasMisQuote(snapshot: Record<string, unknown>) {
  return snapshot.market_current_price_source === "twse_mis" && typeof snapshot.market_current_price === "number"
    && Number.isFinite(snapshot.market_current_price) && snapshot.market_current_price > 0;
}

function packetGaps(
  result: TechnicalIndicatorsCopyPayload,
  snapshot: Record<string, unknown>,
  isMis: boolean,
  quoteDate: string | null,
): string[] {
  const indicators = result.technical_indicators;
  const context = indicators?.input_context;
  const gaps: string[] = [];
  const missing = (...values: unknown[]) => values.some(value => value == null);
  if (getMarketCurrentPrice(snapshot) == null) gaps.push("現價");
  if (["day_open", "day_high", "day_low"].some(field => {
    const value = snapshot[isMis ? `market_${field}` : field];
    return typeof value !== "number" || value <= 0;
  })) gaps.push("行情開高低");
  if (!quoteDate) gaps.push("行情交易日");
  const volume = getAvailableSnapshotVolume(snapshot, indicators);
  if (volume == null) gaps.push("成交量");
  if (!indicators) gaps.push("技術指標");
  else {
    if (!indicators.indicator_data_date) gaps.push("指標日");
    if (context?.hlc_status === "unavailable") gaps.push("日線高低收");
    if (context?.volume_status === "unavailable") gaps.push("成交量序列");
    if ([indicators.return_5d_pct, indicators.return_10d_pct, indicators.return_20d_pct, indicators.return_60d_pct].some(v => v == null)) gaps.push("區間漲跌");
    if (missing(indicators.ma5, indicators.ma20, indicators.ma60, indicators.ma20_slope_pct_5d, indicators.ma60_slope_pct_10d, indicators.bias20)) gaps.push("均線結構");
    if (missing(indicators.prior_low_20d, indicators.prior_high_20d, indicators.distance_to_prior_low_20d_pct, indicators.distance_to_prior_low_20d_atr,
      indicators.distance_to_prior_high_20d_pct, indicators.high_60d, indicators.low_60d, indicators.range_position_60d_pct, indicators.distance_to_high_60d_pct)) gaps.push("區間價位");
    if (missing(indicators.rsi14, indicators.macd_line, indicators.macd_signal, indicators.macd_hist, indicators.macd_hist_trend, indicators.adx, indicators.dmi_plus, indicators.dmi_minus,
      indicators.atr, indicators.atr_pct, indicators.atr_pct_percentile_60d, indicators.bollinger_bandwidth_percentile_60d)) gaps.push("動能與波動");
    if (missing(volume, indicators.avg_volume_20, indicators.avg_volume_60, indicators.obv_trend_20d, indicators.obv_trend_mid_long)) gaps.push("量能與OBV");
    if (!indicators.recent_ohlcv?.length) gaps.push("近10日價量");
    else if (indicators.recent_ohlcv.length < 10 || indicators.recent_ohlcv.some(bar => BAR_FIELDS.some(key => bar[key] == null))) gaps.push("近10日價量不全");
  }
  if (marketAnchors(result.phase1_observation, snapshot.symbol).length < AVWAP_ANCHORS.length) gaps.push("AVWAP");
  const flow = result.institutional_flow;
  if (missing(flow?.foreign_net_1d, flow?.foreign_net_5d, flow?.trust_net_1d, flow?.trust_net_5d,
    flow?.dealer_net_1d, flow?.dealer_net_5d, flow?.unit, flow?.consecutive_buy_days, flow?.consecutive_sell_days)) gaps.push("法人籌碼");
  if (missing(flow?.margin_delta, flow?.margin_balance_delta_pct)) gaps.push("融資");
  const chip = result.chip_stability_context;
  if (missing(chip?.thousand_lot_holder_ratio, chip?.thousand_lot_holder_ratio_delta_pp)) gaps.push("千張大戶");
  const market = result.market_context;
  if (missing(market?.close, market?.above_ma20, market?.volatility_state)) gaps.push("大盤");
  if (market?.relative_strength_20d_pct == null) gaps.push("相對大盤");
  const fund = result.fundamental_data;
  if (missing(fund?.ttm_eps, fund?.pe_current, fund?.pe_percentile, fund?.dividend_yield)) gaps.push("基本面估值");
  if (context?.consistency_issues?.length) gaps.push("指標一致性待核對");
  return gaps;
}

export function buildDataStatus(result: TechnicalIndicatorsCopyPayload, snapshot: Record<string, unknown>) {
  const indicators = result.technical_indicators;
  const context = indicators?.input_context;
  const mode = result.is_final ? "收盤快照" : "盤中快照";
  const confirmation = context?.indicator_close_confirmed === true ? "已收盤確認"
    : context?.indicator_close_confirmed === false ? "尚未收盤確認" : "收盤狀態未確認";
  const isMis = hasMisQuote(snapshot);
  const limit = getPriceLimitLabel(snapshot);
  const time = taipeiTimestamp(isMis ? snapshot.market_quote_time : snapshot.quote_time);
  const quoteDate = time?.slice(0, 10) ?? (isMis && typeof snapshot.market_trade_date === "string" ? snapshot.market_trade_date : null);
  const price = formatPrice(getMarketCurrentPrice(snapshot), typeof snapshot.symbol === "string" ? snapshot.symbol : undefined);
  const gaps = packetGaps(result, snapshot, isMis, quoteDate);
  const quote = isMis ? `｜即時價來源：TWSE MIS（${price}）${limit ? `（${limit}）` : ""}，行情日 ${quoteDate ?? "未提供"}，未納入日K重算` :
    quoteDate && quoteDate !== indicators?.indicator_data_date ? `｜行情日 ${quoteDate}` : "";
  return `${mode}（指標日K截至 ${indicators?.indicator_data_date ?? "未提供"}，${confirmation}）${quote}｜缺口：${gaps.join("、") || "無"}`;
}

const BAR_FIELDS = ["date", "open", "high", "low", "close", "change_pct", "volume", "volume_ratio_20"] as const;
const MARKET_VOLATILITY: Record<string, string> = { stable: "波動平穩", normal: "波動正常", elevated: "波動升高", high: "高波動" };
const RELATIVE_MISSING: Record<string, string> = {
  benchmark_history_missing: "缺大盤歷史", insufficient_aligned_dates: "對齊交易日不足", invalid_window_prices: "區間價格無效",
};

export function formatMarketContext(market: TechnicalIndicatorsCopyPayload["market_context"]) {
  const position = market?.above_ma20 == null ? "位階未提供" : market.above_ma20 ? "上方" : "未高於均線";
  const benchmark = market && (market.close != null || market.above_ma20 != null || market.ma20 != null)
    ? `${market.index_symbol ?? "大盤"} ${formatIndicatorNumber(market.close)}（MA20 ${formatIndicatorNumber(market.ma20)}，${position}，${MARKET_VOLATILITY[market.volatility_state ?? ""] ?? "波動未提供"}，資料日 ${market.data_date ?? "—"}${market.freshness === "stale" ? "，資料落後" : ""}）`
    : "資料未提供";
  const relative = market?.relative_strength_20d_pct == null
    ? `未提供（${RELATIVE_MISSING[market?.relative_strength_missing_reason ?? ""] ?? "缺比較資料"}）`
    : percent(market.relative_strength_20d_pct, true) + (market.aligned_window_end ? `（截至 ${market.aligned_window_end}）` : "");
  return `${benchmark}｜個股近 20 日相對大盤：${relative}`;
}

function flowFacts(flow: TechnicalIndicatorsCopyPayload["institutional_flow"]): string {
  if (!flow) return "資料未提供";
  const unit = flowUnit(flow.unit);
  const actors = [["外資", "foreign"], ["投信", "trust"], ["自營", "dealer"]] as const;
  const values = actors.map(([label, actor]) => {
    const days = actor === "dealer" ? null : flow[`${actor}_consecutive_buy_days`];
    const streak = days == null ? "" : `（連買 ${days} 日）`;
    return `${label} ${formatVolume(flow[`${actor}_net_1d`])} / ${formatVolume(flow[`${actor}_net_5d`])}${streak}`;
  });
  return `近1日 / 近5日${unit ? `（${unit}）` : "（單位未提供）"}：${values.join("｜")}｜合計連買 / 連賣 ${flow.consecutive_buy_days ?? "—"} / ${flow.consecutive_sell_days ?? "—"} 日（${flow.data_date ?? "資料日未提供"}）`;
}

function formatAvwap(observation: Phase1Observation | null | undefined, symbol: unknown, current: number | null) {
  const anchors = marketAnchors(observation, symbol);
  const avwap = AVWAP_ANCHORS.map(([, label]) => {
    const anchor = anchors.find(point => point.label === label);
    if (!anchor) return `${label} —`;
    const distance = current == null ? null : (current / anchor.value - 1) * 100;
    return `${label} ${formatIndicatorNumber(anchor.value)}（距離 ${percent(distance, true)}${anchor.estimated ? "，日資料估算" : ""}）`;
  });
  if (!anchors.length) return formatDataMissingReason(observation?.missing_reason, "資料未提供");
  return `${avwap.join("｜")}（資料日 ${observation?.data_date}）`;
}

function companionFacts(result: TechnicalIndicatorsCopyPayload) {
  const chip = result.chip_stability_context;
  const fundamentals = result.fundamental_data;
  const flow = result.institutional_flow;
  const weeklyChange = chip?.thousand_lot_holder_ratio_delta_pp;
  const delta = weeklyChange == null ? "—" : `${weeklyChange > 0 ? "+" : ""}${weeklyChange.toFixed(2)} pp`;
  const chipRows: FactRow[] = [
    ["三大法人", flowFacts(flow)],
    ["融資餘額變化", `${formatVolume(flow?.margin_delta)}${flow?.margin_delta != null && flow.unit ? ` ${flowUnit(flow.unit)}` : ""}（${percent(flow?.margin_balance_delta_pct, true)}，資料日 ${flow?.data_date ?? "—"}）`],
    ["千張大戶", `持股 ${percent(chip?.thousand_lot_holder_ratio)}｜週變動 ${delta}（資料日 ${chip?.as_of_date ?? "—"}）`],
  ];
  const valuation: FactRow[] = [
    ["TTM EPS", `${formatIndicatorNumber(fundamentals?.ttm_eps)}｜PE ${formatIndicatorNumber(fundamentals?.pe_current)}（歷史分位 ${percent(fundamentals?.pe_percentile)}）｜殖利率 ${percent(fundamentals?.dividend_yield)}`],
    ["資料邊界", DATA_BOUNDARY],
  ];
  const local = result.local_signals;
  const localEvidence = local ? [
    `## 多維本地研究證據${evidenceDate(local.as_of_date)}`,
    ...buildLocalSignalFacts(local).flatMap(({ title, rows }) => [`### ${title}`, ...formatFactLines(rows)]),
  ] : [];
  return { chipRows, valuation, localEvidence };
}

function snapshotChangePercent(snapshot: Record<string, unknown>): number | null {
  if (typeof snapshot.change_percent === "number" && Number.isFinite(snapshot.change_percent)) return snapshot.change_percent;
  const { current_price, previous_close } = snapshot;
  if (typeof current_price !== "number" || current_price <= 0 || !Number.isFinite(current_price) ||
      typeof previous_close !== "number" || previous_close <= 0 || !Number.isFinite(previous_close)) return null;
  return (current_price / previous_close - 1) * 100;
}

export function buildMarketFacts(result: TechnicalIndicatorsCopyPayload, snapshot: Record<string, unknown>, indicators: TechnicalIndicators) {
  const current = getMarketCurrentPrice(snapshot);
  const symbol = typeof snapshot.symbol === "string" ? snapshot.symbol : undefined;
  const limit = getPriceLimitLabel(snapshot);
  const price = formatPrice(current, symbol);
  const quote = price + (hasMisQuote(snapshot) ? "（TWSE MIS 即時）" : "") + (limit ? `（${limit}）` : "");
  const volume = getAvailableSnapshotVolume(snapshot, indicators);
  const volumeRatio = (average: OptionalNumber) => volume != null && average != null && average > 0 ? `${(volume / average).toFixed(2)}x` : "—";
  const volumeContext = indicators.input_context;
  const volumeState = volumeContext?.volume_state === "intraday_cumulative" ? "盤中累計" :
    volumeContext?.volume_state === "full_day" ? "全日" : "狀態未確認";
  const dailyChange = snapshotChangePercent(snapshot);
  const priceRows: FactRow[] = [
    ["現價", `${quote}｜行情開／高／低 ${formatDailyOhlc(snapshot, symbol)}｜原始快照日漲跌 ${percent(dailyChange, true)}`],
    ["區間漲跌", ([5, 10, 20, 60] as const).map(n => `${n}日 ${percent(indicators[`return_${n}d_pct`], true)}`).join("｜")],
    ["均線結構", `MA5 ${formatIndicatorNumber(indicators.ma5)}｜MA20 ${formatIndicatorNumber(indicators.ma20)}（5日斜率 ${percent(indicators.ma20_slope_pct_5d, true, 3)}）｜MA60 ${formatIndicatorNumber(indicators.ma60)}（10日斜率 ${percent(indicators.ma60_slope_pct_10d, true, 3)}）｜BIAS20 ${percent(indicators.bias20, true)}`],
    ["前20日關鍵價位", `支撐 ${formatIndicatorNumber(indicators.prior_low_20d)}（日K距支撐 ${percent(indicators.distance_to_prior_low_20d_pct, true)}，${formatIndicatorNumber(indicators.distance_to_prior_low_20d_atr)} ATR）｜壓力 ${formatIndicatorNumber(indicators.prior_high_20d)}（日K距壓力 ${percent(indicators.distance_to_prior_high_20d_pct, true)}）`],
    ["60日區間", `高 ${formatIndicatorNumber(indicators.high_60d)}（日K距高點 ${percent(indicators.distance_to_high_60d_pct, true)}）｜低 ${formatIndicatorNumber(indicators.low_60d)}｜區間位置 ${percent(indicators.range_position_60d_pct)}`],
    ["AVWAP", formatAvwap(result.phase1_observation, symbol, current)],
  ];
  const momentum: FactRow[] = [
    ["RSI14", formatIndicatorNumber(indicators.rsi14)],
    ["MACD", `線 / 訊號 / 柱體 ${[indicators.macd_line, indicators.macd_signal, indicators.macd_hist].map(v => formatIndicatorNumber(v, 3)).join(" / ")}｜3日變化 ${getTechnicalIndicatorLabel("macd_hist_trend", indicators.macd_hist_trend)}（截至 ${indicators.macd_trend_data_date ?? "—"}）`],
    ["ADX", `${formatIndicatorNumber(indicators.adx)}（+DI ${formatIndicatorNumber(indicators.dmi_plus)} / -DI ${formatIndicatorNumber(indicators.dmi_minus)}）`],
    ["ATR14", `${formatIndicatorNumber(indicators.atr)}（ATR% ${percent(indicators.atr_pct)}，60日 ${formatPercentile(indicators.atr_pct_percentile_60d)}）｜布林帶寬 60日 ${formatPercentile(indicators.bollinger_bandwidth_percentile_60d)}`],
  ];
  const volumeRows: FactRow[] = [
    ["成交量", `${volume == null ? "資料不足" : `${formatVolume(volume)} 股`}（${volumeContext?.volume_data_date ?? "資料日未提供"}，${volumeState}）｜20／60 日均成交量 ${formatAverageVolumes(indicators)} 股｜量／全日均量 ${volumeRatio(indicators.avg_volume_20)} / ${volumeRatio(indicators.avg_volume_60)}`],
    ["OBV", `20日 ${getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_20d)}｜中長期 ${getTechnicalIndicatorLabel("obv_trend", indicators.obv_trend_mid_long)}`],
  ];
  return { priceRows, momentum, volumeRows, ...companionFacts(result) };
}

type LocalSignals = NonNullable<AnalyzeResponse["local_signals"]>;

function evidenceDate(value: string | null | undefined) {
  return value && /^\d{4}-\d{2}-\d{2}$/.test(value) ? `（${value}）` : "";
}

function localAvwapFacts(avwap: LocalSignals["avwap"]) {
  if (avwap?.freshness === "missing") return "尚無快照，可能未納入當日雷達池";
  if (avwap?.freshness === "stale") return "快照已過期";
  if (avwap?.freshness !== "fresh") return "資料不足";
  const lines = AVWAP_ANCHORS.flatMap(([key, label]) => {
    const point = avwap.anchors?.[key];
    if (!point?.available || point.avwap == null || point.avwap <= 0) return [];
    return [`${label} ${formatIndicatorNumber(point.avwap)}（距離 ${percent(point.distance_to_avwap_pct, true)}）`];
  });
  return lines.length ? lines.join("｜") + evidenceDate(avwap.data_date) : "尚無有效錨點";
}

function localFundamentalFacts(f: LocalSignals["fundamental"]): FactRow[] {
  const period = f?.revenue_ym && /^\d{4}-\d{2}$/.test(f.revenue_ym) ? f.revenue_ym : "月份未提供";
  const acceleration = f?.revenue_accelerating == null || f.revenue_yoy_pct == null || f.revenue_mom_pct == null
    ? "加速狀態不明" : f.revenue_accelerating ? "年增加速" : "未見加速";
  const revenue = f?.revenue_status === "stale" ? `${period}（資料已過期）`
    : f?.revenue_status === "unavailable" || !f?.revenue_ym ? "資料不足"
    : `${period}｜年增 ${percent(f.revenue_yoy_pct, true)}｜月增 ${percent(f.revenue_mom_pct, true)}｜${acceleration}`;
  const quality = f?.operating_profit_applicability === "not_applicable" ? "此產業不適用"
    : `${percent(f?.operating_margin_pct)}${f?.non_operating_earnings_reliance ? "｜本業未獲利，留意業外依賴" : ""}`;
  const band = f?.pe_band === "cheap" ? "偏低" : f?.pe_band === "fair" ? "合理區間"
    : f?.pe_band === "expensive" ? "偏高" : "位階資料不足";
  const rank = f?.pe_percentile == null ? "" : `，歷史 ${formatPercentile(f.pe_percentile)}`;
  return [
    ["月營收", revenue],
    ["營業利益率", quality],
    ["近四季 EPS", formatIndicatorNumber(f?.ttm_eps)],
    ["本益比 PE", `${formatIndicatorNumber(f?.pe_current)}（${band}${rank}）`],
  ];
}

function localChipFacts(etf: LocalSignals["active_etf"], chip: LocalSignals["chip"]): FactRow[] {
  const direction = etf?.direction === "mixed" ? "｜方向分歧" : etf?.direction === "none" ? "｜未見異動" : "";
  const funds = etf?.freshness === "fresh"
    ? `增持 ${etf.active_buy_fund_count ?? "—"} 家｜減持 ${etf.active_sell_fund_count ?? "—"} 家${direction}${evidenceDate(etf.as_of_date)}`
    : "近 10 日資料不足";
  const delta = (value: OptionalNumber) => {
    if (chip?.major_holders_freshness === "stale") return "資料已過期";
    if (chip?.major_holders_freshness !== "fresh" || value == null) return "資料不足";
    return `${value > 0 ? "+" : ""}${value.toFixed(2)} 百分點`;
  };
  const lending = chip?.lending_pressure === "elevated" ? "借券壓力偏高"
    : chip?.lending_pressure === "normal" ? "借券壓力正常" : "資料不足";
  return [
    ["主動式 ETF", funds],
    ["千張大戶週變化", delta(chip?.thousand_lot_delta_pct_pts) + evidenceDate(chip?.major_holders_as_of_date)],
    ["四百張以上週變化", delta(chip?.large_holder_400_delta_pct_pts)],
    ["百張以下週變化", delta(chip?.retail_delta_pct_pts)],
    ["借券", lending + evidenceDate(chip?.lending_as_of_date)],
  ];
}

export function buildLocalSignalFacts(signals: LocalSignals) {
  const peer = signals.peer_strength;
  const industry = peer?.industry_name?.trim();
  const relative = (excess: OptionalNumber, rank: OptionalNumber) =>
    `超額 ${percent(excess == null ? null : excess * 100, true)}｜${formatPercentile(rank)}`;
  const peers: FactRow[] = [
    ["所屬產業", industry && /[\u3400-\u9fff]/.test(industry) ? industry : "資料不足"],
    ["同業 20 日", relative(peer?.industry_excess_return_20d, peer?.industry_return_percentile)],
    ["同市場 20 日", relative(peer?.market_excess_return_20d, peer?.market_return_percentile)],
    ["產業間 20 日排名", formatPercentile(peer?.industry_rank_percentile)],
    ["雷達 AVWAP", localAvwapFacts(signals.avwap)],
  ];
  return [
    { title: "營收與本業品質", rows: localFundamentalFacts(signals.fundamental) },
    { title: "主動式 ETF 與大戶籌碼", rows: localChipFacts(signals.active_etf, signals.chip) },
    { title: "同業強弱與 AVWAP 觀察線", rows: peers },
  ];
}

function formatFactLines(rows: FactRow[]): string[] {
  return rows.map(([label, value]) => `- ${label}：${value}`);
}

export function buildTechnicalIndicatorsCopyText(
  result: TechnicalIndicatorsCopyPayload,
  snapshot: Record<string, unknown>,
): string {
  const symbol = typeof snapshot.symbol === "string" ? snapshot.symbol : "—";
  const name = getAnalyzeSymbolName(result, snapshot);
  const lines = [
    `# ${symbol}${name ? ` ${name}` : ""}｜客觀市場資料包`,
    `- 資料狀態：${buildDataStatus(result, snapshot)}`,
    `- 大盤環境：${formatMarketContext(result.market_context)}`,
  ];
  const indicators = result.technical_indicators;
  if (!indicators) {
    const { chipRows, valuation, localEvidence } = companionFacts(result);
    return [
      ...lines, "- 技術指標：資料不足",
      `- AVWAP：${formatAvwap(result.phase1_observation, symbol, getMarketCurrentPrice(snapshot))}`,
      ...formatFactLines(chipRows), ...formatFactLines(valuation),
      ...localEvidence,
    ].join("\n");
  }
  const facts = buildMarketFacts(result, snapshot, indicators);
  const bars = formatRecentBars(indicators);
  return [
    ...lines,
    "## 1. 價位結構與波段位階", ...formatFactLines(facts.priceRows),
    "## 2. 動能與波動", ...formatFactLines(facts.momentum),
    "## 3. 量能與籌碼", ...formatFactLines(facts.volumeRows), ...formatFactLines(facts.chipRows),
    "## 4. 基本面估值", ...formatFactLines(facts.valuation),
    "## 5. 近 10 交易日價量序列",
    ...(bars.length ? [
      `| ${BAR_COLUMNS.join(" | ")} |`, "| --- | ---: | ---: | ---: | ---: | ---: | ---: |",
      ...bars.map(cells => `| ${cells.join(" | ")} |`),
    ] : ["- 近 10 交易日價量序列：資料不足"]),
    ...facts.localEvidence,
  ].join("\n");
}

export function buildTechnicalIndicatorsNeutralPromptCopyText(
  result: TechnicalIndicatorsCopyPayload,
  snapshot: Record<string, unknown>,
): string {
  return [
    "請僅依據以下客觀資料分析，不可捏造未提供的事件或數據。",
    "請區分「短波段（5–10 日）」與「中波段（20–60 日）」視角，分別整理：",
    "(1) 正面結構證據",
    "(2) 主要風險與反面理由",
    "(3) 關鍵攻防價位與觀察條件",
    "(4) 需自行確認的外部事件風險",
    "",
    buildTechnicalIndicatorsCopyText(result, snapshot),
  ].join("\n");
}

export async function writeClipboardText(text: string): Promise<void> {
  if (navigator.clipboard?.writeText) {
    await navigator.clipboard.writeText(text);
    return;
  }

  const textarea = document.createElement("textarea");
  textarea.value = text;
  textarea.setAttribute("readonly", "");
  textarea.style.position = "fixed";
  textarea.style.top = "-9999px";
  textarea.style.left = "-9999px";
  document.body.appendChild(textarea);
  textarea.select();

  try {
    const copied = document.execCommand("copy");
    if (!copied) throw new Error("Copy command failed");
  } finally {
    document.body.removeChild(textarea);
  }
}

export function formatKdEvent(indicators: TechnicalIndicators): string {
  if (indicators.kd_signal === "neutral") return "無新交叉";
  const label = getTechnicalIndicatorLabel("kd_signal", indicators.kd_signal, "無法更新");
  return indicators.input_context?.indicator_mode === "intraday_estimate" ? `盤中${label}（尚未收盤確認）` : label;
}

export function formatDonchianState(indicators: TechnicalIndicators, displayPrice?: number | null): string {
  const upper = indicators.donchian_upper;
  const lower = indicators.donchian_lower;
  if (displayPrice == null || upper == null || lower == null) return "資料不足，無法比較";
  if (displayPrice > upper) return "高於唐奇安上緣";
  if (displayPrice < lower) return "低於唐奇安下緣";
  if (displayPrice === upper) return "觸及唐奇安上緣，尚未突破";
  if (displayPrice === lower) return "觸及唐奇安下緣，尚未跌破";
  return "現價位於唐奇安通道內";
}

function donchianEvent(indicators: TechnicalIndicators, price: number | null, quoteDate: string | null): string {
  const context = indicators.input_context;
  if (!quoteDate) return "無法確認（行情交易日未知）；僅可計算價格位置";
  if (!context?.breakout_baseline_through || quoteDate <= context.breakout_baseline_through) return "無法確認（行情未晚於突破基準日期）";
  if (price == null || indicators.donchian_upper == null || indicators.donchian_lower == null) return "無法確認（價格或通道資料不足）";
  if (price <= indicators.donchian_upper && price >= indicators.donchian_lower) return "快照價未越界，未形成突破";
  if (context.breakout_close_confirmed === true && quoteDate === indicators.indicator_data_date && price === context.indicator_close) return "收盤價已越界；新交叉事件仍需前次價格確認";
  return "快照價已越界，尚未收盤確認；新突破事件仍需前次價格確認";
}

export function formatBollingerState(indicators: TechnicalIndicators, displayPrice?: number | null): string {
  const close = displayPrice ?? indicators.input_context?.breakout_reference_price;
  const upper = indicators.bollinger_upper;
  const lower = indicators.bollinger_lower;
  if (close != null && upper != null && lower != null) {
    if (close > upper) return "高於上軌";
    if (close < lower) return "低於下軌";
    if (upper <= lower) return "區間平坦";
    if (close >= upper * 0.99) return "接近上軌";
    if (close <= lower * 1.01) return "接近下軌";
    return close >= (upper + lower) / 2 ? "中軌上方" : "中軌下方";
  }
  if (close != null && upper != null && close > upper) return "高於上軌";
  if (close != null && lower != null && close < lower) return "低於下軌";
  return getTechnicalIndicatorLabel("bollinger_position", indicators.bollinger_position);
}

function taipeiTimestamp(value: unknown): string | null {
  if (typeof value !== "string" || !/(Z|[+-]\d{2}:\d{2})$/.test(value)) return null;
  const date = new Date(value);
  if (!Number.isFinite(date.getTime())) return null;
  return `${new Intl.DateTimeFormat("sv-SE", {
    timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
    hour: "2-digit", minute: "2-digit", second: "2-digit", hourCycle: "h23",
  }).format(date)} +08:00`;
}

export function buildIndicatorSourceRows(
  indicators: TechnicalIndicators,
  snapshot: Record<string, unknown>,
): Array<[string, string]> {
  const context = indicators.input_context;
  const isMis = snapshot.market_current_price_source === "twse_mis";
  const quoteTime = taipeiTimestamp(isMis ? snapshot.market_quote_time : snapshot.quote_time);
  const fetchedTime = taipeiTimestamp(snapshot.fetched_at);
  const quoteDate = quoteTime?.slice(0, 10)
    ?? (isMis && typeof snapshot.market_trade_date === "string" ? snapshot.market_trade_date : null);
  const mode = context?.indicator_mode;
  const volume = getAvailableSnapshotVolume(snapshot, indicators);
  const average = indicators.avg_volume_20;
  const kdOrder = indicators.kd_k != null && indicators.kd_d != null
    ? indicators.kd_k > indicators.kd_d ? "K > D" : indicators.kd_k < indicators.kd_d ? "K < D" : "K = D"
    : "資料不足";
  return [
    ["行情交易日", quoteDate ?? "未提供"],
    ["行情／指標日期核對", quoteDate && indicators.indicator_data_date
      ? quoteDate === indicators.indicator_data_date ? "同一交易日" : "不同交易日；日線指標未以所列現價重算"
      : "資料不足，無法核對"],
    ["行情時間", quoteTime ?? "未提供"],
    ["原始快照擷取時間（非成交時間）", fetchedTime ?? "未提供"],
    ["歷史完整日K截至", context?.history_completed_through ?? "未確認"],
    ["指標所屬交易日", indicators.indicator_data_date ?? "未確認"],
    ["指標狀態", mode === "completed_daily" ? "完整日線收盤" : mode === "intraday_estimate" ? "日線盤中暫估" : "未確認"],
    ["即時價是否納入指標重算", "否（另外取得的行情價未併入原始日K）"],
    ["指標模式", mode === "intraday_estimate" ? "當日日線盤中暫估" : mode === "completed_daily" ? "僅使用已完成日線" : "未確認"],
    ["指標日K收盤確認", context?.indicator_close_confirmed === true ? "是" : context?.indicator_close_confirmed === false ? "否" : "未確認"],
    ["原始快照參考價", formatIndicatorNumber(context?.breakout_reference_price, 2)],
    ["指標末根日K收盤／盤中價", formatIndicatorNumber(context?.indicator_close, 2)],
    ["指標輸入", "使用原始日K序列；未把另外取得的即時現價塞入序列重算。"],
    ["日線高低收輸入", context?.hlc_status === "complete" ? "齊全（以指標資料日為準）" : context?.hlc_status === "unavailable" ? "不完整，依賴高低價的指標無法更新" : "未提供，無法確認"],
    ["突破事件", donchianEvent(indicators, getMarketCurrentPrice(snapshot), quoteDate)],
    ["突破比較說明", "以所列現價比較完整日K基準；即時越界不代表收盤突破。"],
    ["突破基準截至", context?.breakout_baseline_through ?? "未確認"],
    ["KD 排列", kdOrder],
    ["前一交易日 K／D", `${formatIndicatorNumber(indicators.kd_previous_k, 2)} / ${formatIndicatorNumber(indicators.kd_previous_d, 2)}`],
    ["＋DI／−DI", `${formatIndicatorNumber(indicators.dmi_plus, 2)} / ${formatIndicatorNumber(indicators.dmi_minus, 2)}`],
    ["OBV 訊號判定期間", context?.obv_lookback != null ? `比較末根與 ${context.obv_lookback} 個交易日前的價格與 OBV 淨變化，非獨立資金流入證據。` : "未提供"],
    ["成交量單位／來源", `股／${context?.volume_source === "history_fallback" ? "沿用歷史日線量" : context?.volume_source === "realtime" ? "原始行情快照" : "來源未確認"}`],
    ["成交量資料日／狀態", `${context?.volume_data_date ?? "未提供"} / ${context?.volume_state === "full_day" ? "全日" : context?.volume_state === "intraday_cumulative" ? "盤中累計" : "未確認"}`],
    ["20日均量口徑", context && mode !== "unknown" ? `完整日均量；${context.volume_average_excludes_signal_bar ? "排除當日未完成日K" : "包含最新完整日K"}` : "未確認"],
    ["快照成交量／20日完整日均量", volume != null && average != null && average > 0 ? `${(volume / average).toFixed(2)} 倍（不是同時段量比）` : "—"],
    ["日線來源／價格還原", `${context?.history_source ?? "未提供"} / ${context?.price_adjustment ?? "未提供"}`],
    ["MA20 5日斜率公式", "(MA20[t] / MA20[t-5] - 1) × 100%；t 為完整日K末日"],
    ["MA60 10日斜率公式", "(MA60[t] / MA60[t-10] - 1) × 100%；t 為完整日K末日"],
    ["一致性檢查", context?.consistency_issues ? context.consistency_issues.length ? context.consistency_issues.join("；") : "可檢查項目通過；缺資料項目不視為通過" : "未執行"],
  ];
}
