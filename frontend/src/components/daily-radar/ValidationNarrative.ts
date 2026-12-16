import type {
  DailyRadarObservationStats as Stats, DailyRadarPoolComparison, DailyRadarResearchConfidence,
  DailyRadarValidationCohort,
} from "../../lib/dailyRadarTypes";
import {
  drawdownMetric, isPartial, lead, meansAvailable, observationCoverage, percent, poolMetric, poolPartialLabel, poolUnavailable,
  publishable, riskPartialLabel, tailMetric, unavailable, type RateKey,
} from "./ValidationHelpers";

export type ValidationScope = "top_3" | "top_5" | "all_selected";
export type ReturnBasis = "next_open" | "signal_close";
export const nextOpenModes = [
  ["cost_scenarios", "純價格持有到期"],
  ["total_return_scenarios", "含現金股息總報酬"],
  ["stop_loss_scenarios", "觸及防守停損對照"],
] as const;
export type NextOpenMode = (typeof nextOpenModes)[number][0];

export const scopes = {
  top_3: { label: "優先觀察（前 3 檔）", short: "前 3 檔", pool: "top_3", remaining: "remaining_after_3", limit: 3 },
  top_5: { label: "延伸範圍（前 5 檔）", short: "前 5 檔", pool: "top_5", remaining: "remaining_after_5", limit: 5 },
  all_selected: { label: "全部入池", short: "全部入池", pool: "selected", remaining: null, limit: Infinity },
} as const;
export const horizons = [5, 10, 20, 40, 60] as const;

export function adjustCostReturn(value: number | null | undefined, costPct: number): number | null {
  return value == null ? null : value - costPct;
}

export function distribution(s?: Stats) {
  if (!s || !publishable(s)) return null;
  const outcomes = [
    { label: "突破確認", count: s.status_counts.confirmed ?? 0, color: "bg-positive" },
    { label: "滿期盤整未表態", count: s.status_counts.unconfirmed ?? 0, color: "bg-signal" },
    { label: "突破前失效", count: s.status_counts.invalidated ?? 0, color: "bg-negative" },
  ];
  // A missing counter can stand for zero only when the categories account for every evaluated outcome.
  if (outcomes.some(({ count }) => !Number.isInteger(count) || count < 0) ||
      outcomes.reduce((sum, { count }) => sum + count, 0) !== s.evaluated_observation_count) return null;
  return outcomes.map(outcome => ({ ...outcome, fraction: outcome.count / s.evaluated_observation_count }));
}

type CalendarOptions = { calendarGap?: boolean; effectiveDate?: string | null };

export function breakoutNarrative(s: Stats | undefined, days: number, options?: CalendarOptions) {
  if (unavailable(s) === "樣本累積中") {
    const count = s?.immature_observation_count ?? 0;
    if (count <= 0) return "目前尚無有效首次觀察。";
    if (options?.calendarGap) return options.effectiveDate
      ? `截至 ${options.effectiveDate} 尚有 ${count} 筆首次觀察未滿期，交易日曆尚未更新至查詢日。`
      : `交易日曆證據不足，暫無法確認這 ${count} 筆首次觀察是否已滿期。`;
    return `目前有 ${count} 筆首次觀察仍在等待滿期，屬於正常累積。`;
  }
  const missing = "覆蓋率不足或有資料缺口，暫不計算整體比率。";
  if (!s || !publishable(s)) return missing;
  const prefix = isPartial(s) ? `${observationCoverage(s)}中，` : "";
  const closed = `${prefix}已滿期結案 ${s.evaluated_observation_count} 筆首次觀察中，`;
  const count = s.immature_observation_count;
  let immatureNote = "";
  if (count > 0) {
    if (!options?.calendarGap) immatureNote = `（另有 ${count} 筆尚未滿期）`;
    else if (options.effectiveDate) immatureNote = `（截至 ${options.effectiveDate} 另有 ${count} 筆未滿期）`;
    else immatureNote = `（另有 ${count} 筆滿期狀態待日曆確認）`;
  }
  const outcomes = distribution(s);
  if (outcomes) {
    const [confirmed, unconfirmed, invalidated] = outcomes;
    return `${closed}${confirmed.count} 筆在 ${days} 日內站上壓力、${invalidated.count} 筆先跌破支撐、${unconfirmed.count} 筆盤整未表態。${immatureNote}`;
  }
  if (s.confirmation_rate == null || s.invalidation_rate == null) return missing;
  return `${closed}突破確認率 ${percent(s.confirmation_rate, 100)}、突破前失效率 ${percent(s.invalidation_rate, 100)}。${immatureNote}`;
}

export function waitingNarrative(s?: Stats, options?: CalendarOptions) {
  if (!s || !meansAvailable(s)) {
    if (unavailable(s) !== "樣本累積中") return "資料不足，暫無法判讀等待天數與期間回撤。";
    const count = s?.immature_observation_count ?? 0;
    if (count <= 0) return "目前尚無有效首次觀察，暫無法估計等待天數與回撤。";
    if (options?.calendarGap) return options.effectiveDate
      ? `截至 ${options.effectiveDate} 尚有 ${count} 筆未滿期，待日曆更新並滿期後才可估計等待天數與回撤。`
      : "交易日曆證據不足，暫無法判定等待天數與期間回撤。";
    return "尚待滿期，累積有效觀察後才可估計等待天數與回撤。";
  }
  const wait = s.mean_lead_trading_days == null ? "突破等待天數尚無資料" : `確認突破的股票平均等 ${lead(s)}`;
  const decline = s.mean_waiting_max_adverse_excursion_pct == null
    ? "等待期間的回撤尚無資料" : `所有有效觀察在等待期間的最大回撤平均為 ${percent(s.mean_waiting_max_adverse_excursion_pct)}`;
  const coverage = isPartial(s) ? observationCoverage(s) : !s.coverage_complete ? "部分樣本" : "";
  return `${coverage ? coverage + "中，" : ""}${wait}，${decline}。`;
}

export function returnNarrative(cohort: DailyRadarValidationCohort, days: number, scope: ValidationScope, basis: ReturnBasis, cost: string) {
  const research = cohort.research_pool_comparison?.[days]?.cost_scenarios[basis === "next_open" ? cost : "0"];
  const comparison = basis === "next_open" ? research : cohort.pool_comparison?.[days];
  const key = scopes[scope].pool;
  const stats = comparison?.[key];
  const risk = basis === "next_open" ? research?.[key] : undefined;
  const winRate = poolMetric(stats, stats?.positive_excess_rate, true);
  const excess = poolMetric(stats, stats?.median_excess_return_pct);
  const availability = poolUnavailable(stats);
  const partial = poolPartialLabel(stats);
  const basisNote = basis === "signal_close" ? "訊號日收盤起算，未扣交易成本"
    : Number(cost) > 0 ? `次日開盤起算，報酬已扣假設成本 ${cost}% · 純價格持有到期` : "次日開盤起算，假設總成本 0% · 純價格持有到期";
  const median = stats?.median_excess_return_pct;
  const typical = median == null ? "" : median === 0 ? "中位數與大盤持平。" :
    `以中位數來看，報酬${median > 0 ? "領先" : "落後"}大盤 ${Math.abs(median).toFixed(1)} 個百分點。`;
  const summary = availability === "尚待滿期" ? "這批訊號尚待滿期。"
    : availability || stats?.positive_excess_rate == null ? "勝大盤比例資料不足。"
    : `${partial ? partial + "，" : ""}${winRate} 的訊號跑贏同期大盤。${typical}`;
  return {
    comparison, confidence: research?.confidence, winRate, excess, partial, basisNote,
    drawdown: risk ? drawdownMetric(risk, risk.median_adverse_excursion_pct) : "—",
    riskPartial: riskPartialLabel(risk),
    tail: risk ? tailMetric(risk) : "—",
    summary: summary + (basis === "signal_close" ? "此口徑未提供回撤與最差 10% 平均。" : ""),
  };
}

export function confidenceVerdict(ci: DailyRadarResearchConfidence) {
  switch (ci.status) {
    case "insufficient_blocks": return "觀察期尚短，暫無法下定論";
    case "incomplete_coverage": return "兩組的樣本覆蓋或比較基準不足";
    case "calendar_missing": return "交易日曆不足，無法判定完整日期區塊";
    case "sparse_comparable_dates": return "可配對日期太少，暫無法判定差異";
    case "strategy_unknown": return "策略版本不完整，暫無法比較";
    case "estimated":
      if (ci.lower_pct == null || ci.upper_pct == null) return "估計區間資料不足";
      if (ci.lower_pct > 0) return "有統計證據顯示入池組表現較佳";
      if (ci.upper_pct < 0) return "統計顯示未入選組表現較佳，宜保守看待";
      return "差異尚未達統計顯著，仍在隨機波動範圍";
  }
}

export function confidenceProgress(ci: DailyRadarResearchConfidence) {
  if (ci.status === "incomplete_coverage" || (ci.status === "strategy_unknown" && !ci.coverage_basis))
    return "配對日期與完整區塊尚無法確認";
  if (ci.status === "calendar_missing" || ci.effective_block_count == null)
    return `${ci.paired_date_count} 個配對日期，完整日期區塊無法判定`;
  return `已累積 ${ci.effective_block_count} / ${ci.minimum_blocks} 個完整日期區塊，${ci.paired_date_count} 個配對日期`;
}

export function confidenceSummary(ci?: DailyRadarResearchConfidence) {
  if (!ci) return "尚無次日開盤配對檢定資料。";
  const estimate = ci.status === "insufficient_blocks" && ci.mean_difference_pct != null
    ? `，每日平均超額差點估計 ${percent(ci.mean_difference_pct)}` : "";
  const bounds = ci.status === "estimated" && ci.lower_pct != null && ci.upper_pct != null
    ? `，95% 估計區間 ${percent(ci.lower_pct)} ～ ${percent(ci.upper_pct)}` : "";
  return `次日開盤配對檢定${ci.coverage_basis === "partial" ? "（部分樣本）" : ""}：${confidenceVerdict(ci)}。${confidenceProgress(ci)}${estimate}${bounds}。`;
}

export function rankDifference(a: Stats | undefined, b: Stats | undefined, key: RateKey) {
  const label = key === "confirmation_rate" ? "突破率" : "失效率";
  if (!a || !b || !publishable(a) || !publishable(b) || a[key] == null || b[key] == null) {
    const issue = [a, b].filter(s => !s || !publishable(s) || s[key] == null);
    const pending = issue.every(s => unavailable(s) === "樣本累積中");
    return { pp: null, text: pending ? "樣本累積中" : "資料不足", tone: "text-text-muted" };
  }
  // Remove binary floating-point noise at inclusive decision boundaries (5 and 2 pp).
  const pp = Math.round((a[key] - b[key]) * 1e10) / 1e8;
  if (pp === 0) return { pp, text: `${label}與其餘持平`, tone: "text-text-secondary" };
  const better = key === "confirmation_rate" ? pp > 0 : pp < 0;
  const magnitude = Math.abs(pp) < .05 ? "不到 0.1" : Math.abs(pp).toFixed(1);
  return { pp, text: `${label}${pp > 0 ? "高" : "低"} ${magnitude} pp（${better ? "較佳" : "較弱"}）`,
    tone: better ? "text-positive" : "text-negative" };
}

export function rankingVerdict(groups: Record<string, Stats> | undefined, scope: "top_3" | "top_5") {
  const { remaining, short } = scopes[scope];
  const a = groups?.[scope], b = groups?.[remaining];
  const breakout = rankDifference(a, b, "confirmation_rate");
  const invalidation = rankDifference(a, b, "invalidation_rate");
  let badge = "與其餘候選相近";
  if (breakout.pp == null || invalidation.pp == null) {
    badge = [breakout, invalidation].some(d => d.text === "資料不足") ? "資料不足" : "樣本累積中";
  } else if (breakout.pp >= 5 && invalidation.pp <= 2) badge = `${short}較有優勢`;
  else if (breakout.pp >= 5) badge = `${short}較常突破，也較常先跌破支撐`;
  else if (breakout.pp <= -5 || invalidation.pp >= 5) badge = `${short}未顯著領先`;
  else if (invalidation.pp <= -5) badge = `${short}較少先跌破支撐`;
  const coverage = [a, b].map((s, i) => s && publishable(s) && isPartial(s)
    ? `${i === 0 ? short : "其餘候選"}為${observationCoverage(s)}` : null).filter(Boolean).join("，");
  return { badge, breakout, invalidation, coverage };
}

export function selectedVerdict(comparison?: DailyRadarPoolComparison) {
  const selected = comparison?.selected, shadow = comparison?.comparable_shadow;
  const a = selected?.median_excess_return_pct, b = shadow?.median_excess_return_pct;
  const medians = `超額報酬中位數：全部入池 ${poolMetric(selected, a)}，未入選對照組 ${poolMetric(shadow, b)}。`;
  const coverage = [poolPartialLabel(selected), poolPartialLabel(shadow)].map((label, i) =>
    label ? `${i ? "未入選對照組" : "全部入池"}為${label}` : "").filter(Boolean).join("，");
  const missing = [poolUnavailable(selected), poolUnavailable(shadow)].filter(Boolean);
  let badge: string;
  if (missing.length) badge = missing.every(reason => reason === "尚待滿期") ? "樣本累積中" : "資料不足";
  else if (a == null || b == null) badge = "資料不足";
  else if (!selected?.benchmark_symbols.length || selected.benchmark_symbols.join() !== shadow?.benchmark_symbols.join())
    badge = "兩組缺少共同大盤基準";
  else badge = a === b ? "兩組超額中位數持平" : a > b ? "入池組超額中位數較高" : "未入選組超額中位數較高";
  return { badge, medians, coverage };
}
