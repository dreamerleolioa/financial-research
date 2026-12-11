import type {
  DailyRadarObservationStats as Stats,
  DailyRadarPoolComparison,
  DailyRadarPoolQualityStats as PoolStats,
  DailyRadarResearchQualityStats,
  DailyRadarValidationResponse,
} from "../../lib/dailyRadarTypes";

export const panel = "min-w-0 rounded-[14px] border border-border bg-surface-raised p-4 shadow-panel md:p-5";
export const selectClass =
  "mt-1 block min-h-10 max-w-full rounded-lg border border-border bg-surface px-3 text-sm text-text-primary";
export const percent = (value: number | null | undefined, scale = 1) =>
  value == null ? "—" : `${(value * scale).toFixed(1)}%`;
export const lead = (s: Stats) =>
  s.mean_lead_trading_days == null ? "—" : `${s.mean_lead_trading_days.toFixed(1)} 天`;

// Older responses count skipped market events alongside missing validations.
export const marketEventReasons = {
  stock_split_in_window: "期間包含拆併股",
  stock_distribution_in_window: "期間包含除權配股",
  cash_reduction_in_window: "期間包含現金減資",
  target_session_suspended: "目標交易日停牌",
  trading_terminated_in_window: "期間終止交易",
};

function excludedSkips(reasons: Record<string, number>) {
  return Object.keys(marketEventReasons).reduce((count, reason) => count + (reasons[reason] ?? 0), 0);
}

export function gapCount(s: Stats) {
  return s.data_gap_count ?? s.missing_outcome_count + s.missing_diagnostic_count +
    Math.max(0, s.skipped_validation_count - excludedSkips(s.missing_reasons)) + (s.status_counts.insufficient_data ?? 0);
}

export function hasGaps(s?: Stats) {
  return s !== undefined && (gapCount(s) > 0 || !s.ranking_pool_complete);
}

function coverageFraction(evaluated: number, s: Pick<Stats, "evaluable_count" | "coverage_ratio">) {
  // The saved ratio is rounded. Use the counts to decide the 85% boundary.
  return s.evaluable_count != null && s.evaluable_count > 0 ? evaluated / s.evaluable_count : s.coverage_ratio;
}

export function coveragePercent(evaluated: number, s: Pick<Stats, "evaluable_count" | "coverage_ratio">) {
  const fraction = coverageFraction(evaluated, s);
  if (fraction === 0) return "尚無有效樣本";
  // A rounded display value must not move an insufficient group across the publication threshold.
  if (fraction != null && fraction < 0.85 && percent(fraction, 100) === "85.0%") return "低於 85%";
  return percent(fraction, 100);
}

export function isPartial(s: Stats) {
  return s.coverage_status === "partial" || (!s.coverage_status && s.confirmation_rate != null && !s.coverage_complete);
}

function observationFraction(s: Stats) {
  const fraction = coverageFraction(s.evaluated_observation_count, s);
  if (fraction != null || s.coverage_status || !s.evaluated_observation_count) return fraction;
  // Older observation summaries have both parts of the evaluable population, but no saved ratio.
  return s.evaluated_observation_count / (s.evaluated_observation_count + gapCount(s));
}

export function publishable(s?: Stats) {
  if (!s?.evaluated_observation_count || !s.ranking_pool_complete) return false;
  const fraction = observationFraction(s);
  if (fraction != null && fraction < 0.85) return false;
  if (isPartial(s)) return fraction != null;
  return s.coverage_status ? s.coverage_status === "complete" : s.coverage_complete;
}

export function meansAvailable(s?: Stats) {
  if (!s?.evaluated_observation_count || !s.ranking_pool_complete) return false;
  return s.coverage_status ? publishable(s) : (observationFraction(s) ?? 0) >= .85;
}

export function unavailable(s?: Stats) {
  if (!s) return "資料不足";
  if (!s.evaluated_observation_count && !hasGaps(s)) return "樣本累積中";
  const fraction = observationFraction(s);
  return fraction != null && fraction < .85 ? "資料不足（低於 85%）" : "資料不足";
}

export function observationCoverage(s: Stats) {
  if (!publishable(s)) return unavailable(s);
  const fraction = observationFraction(s);
  if (isPartial(s)) return fraction == null ? "部分樣本" : `部分樣本（${percent(fraction, 100)}）`;
  return "完整";
}

export type RateKey = "confirmation_rate" | "invalidation_rate";
export function rate(s: Stats | undefined, key: RateKey) {
  return s && publishable(s) && s[key] != null ? percent(s[key], 100) : unavailable(s);
}

export const poolGroups = [
  ["selected", "全部入池"],
  ["top_3", "每日前 3 檔"],
  ["top_5", "每日前 5 檔"],
  ["comparable_shadow", "未入選對照組"],
] as const;

export function poolDataGaps(s: PoolStats & { missing_reasons?: Record<string, number> }) {
  const excluded = s.excluded_event_count ?? (s.missing_reasons ? excludedSkips(s.missing_reasons) : 0);
  return s.data_gap_count ?? s.missing_outcome_count + s.missing_metric_count + Math.max(0, s.skipped_count - excluded);
}

export function poolUnavailable(s?: PoolStats) {
  if (!s) return "資料不足";
  if (s.immature_count > 0 && !poolDataGaps(s) && (s.evaluable_count === 0 || s.sample_count === s.immature_count))
    return "尚待滿期";
  const fraction = coverageFraction(s.evaluated_count, s);
  if (fraction != null && fraction < .85) return "資料不足（低於 85%）";
  if (!s.evaluated_count || s.coverage_status === "insufficient" ||
      (s.coverage_status === "partial" && fraction == null) || (!s.coverage_status && !s.coverage_complete))
    return "資料不足或尚待累積";
  return null;
}

export function poolPartialLabel(s?: PoolStats) {
  if (!s || s.coverage_status !== "partial" || poolUnavailable(s)) return null;
  return `部分樣本 ${percent(coverageFraction(s.evaluated_count, s), 100)}`;
}

export function poolMetric(s: PoolStats | undefined, value: number | null | undefined, isRate = false) {
  return poolUnavailable(s) ?? percent(value, isRate ? 100 : 1);
}

export function drawdownMetric(s: DailyRadarResearchQualityStats, value: number | null) {
  const unavailable = poolUnavailable(s);
  if (unavailable) return unavailable;
  const evaluable = s.evaluable_count ?? (s.evaluated_count + poolDataGaps(s));
  if (s.risk_sample_count * 100 < evaluable * 85) return "資料不足（低於 85%）";
  return percent(value);
}

export function riskPartialLabel(s?: DailyRadarResearchQualityStats): string | null {
  if (!s || poolUnavailable(s)) return null;
  const evaluable = s.evaluable_count ?? (s.evaluated_count + poolDataGaps(s));
  if (evaluable <= 0 || s.risk_sample_count * 100 < evaluable * 85) return null;
  if (s.risk_sample_count < evaluable || s.missing_risk_count > 0)
    return `回撤樣本 ${s.risk_sample_count}/${evaluable} 筆（${percent(s.risk_sample_count / evaluable, 100)}）`;
  return null;
}

export function tailMetric(s: DailyRadarResearchQualityStats) {
  return poolUnavailable(s) ?? (s.evaluated_count < 10 ? "需至少 10 筆樣本" : percent(s.worst_decile_mean_return_pct));
}

export function captureShare(report: DailyRadarPoolComparison) {
  if (report.observed_positive_capture_share == null || poolUnavailable(report.selected) || poolUnavailable(report.comparable_shadow))
    return "資料不足或尚待累積";
  return percent(report.observed_positive_capture_share, 100);
}

export function calendarIssue(data: DailyRadarValidationResponse) {
  return (
    data.effective_as_of_date === null ||
    data.calendar_through_date === null ||
    (data.effective_as_of_date !== undefined && data.effective_as_of_date < data.as_of_date)
  );
}

export function cutoffLabel(data: DailyRadarValidationResponse) {
  if (data.effective_as_of_date === null || data.calendar_through_date === null)
    return `日曆證據不足，統計基準日無法確認，查詢日 ${data.as_of_date}`;
  if (data.effective_as_of_date && data.effective_as_of_date < data.as_of_date)
    return `統計基準日（日曆確認至）${data.effective_as_of_date}，查詢日 ${data.as_of_date}`;
  if (data.effective_as_of_date === data.as_of_date) return `統計基準日與查詢日同為 ${data.as_of_date}`;
  return `查詢日 ${data.as_of_date}`;
}
