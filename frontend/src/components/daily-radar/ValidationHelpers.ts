import type { DailyRadarObservationStats as Stats, DailyRadarValidationResponse } from "../../lib/dailyRadarTypes";

export const panel = "min-w-0 rounded-[14px] border border-border bg-surface-raised p-4 shadow-panel md:p-5";
export const selectClass =
  "mt-1 block min-h-10 max-w-full rounded-lg border border-border bg-surface px-3 text-sm text-text-primary";
export const percent = (value: number | null | undefined, scale = 1) =>
  value == null ? "—" : `${(value * scale).toFixed(1)}%`;
export const lead = (s: Stats) =>
  s.mean_lead_trading_days == null ? "—" : `${s.mean_lead_trading_days.toFixed(1)} 天`;

// Older responses count skipped market events alongside missing validations.
const excludedEvents = [
  "stock_split_in_window",
  "stock_distribution_in_window",
  "cash_reduction_in_window",
  "target_session_suspended",
  "trading_terminated_in_window",
];

export function gapCount(s: Stats) {
  if (s.data_gap_count != null) return s.data_gap_count;
  const excludedSkips = excludedEvents.reduce((count, reason) => count + (s.missing_reasons[reason] ?? 0), 0);
  return (
    s.missing_outcome_count +
    s.missing_diagnostic_count +
    Math.max(0, s.skipped_validation_count - excludedSkips) +
    (s.status_counts.insufficient_data ?? 0)
  );
}

export function hasGaps(s?: Stats) {
  return s !== undefined && gapCount(s) > 0;
}

export function isPartial(s: Stats) {
  return (
    s.coverage_status === "partial" ||
    (s.coverage_status === undefined && s.confirmation_rate != null && !s.coverage_complete)
  );
}

export function meetsPartialThreshold(s: Stats) {
  if (s.evaluable_count != null && s.evaluable_count > 0)
    return s.evaluated_observation_count * 100 >= s.evaluable_count * 85;
  return s.coverage_ratio == null ? undefined : s.coverage_ratio >= 0.85;
}

export function publishable(s?: Stats) {
  if (!s || !s.evaluated_observation_count || !s.ranking_pool_complete) return false;
  if (isPartial(s)) return meetsPartialThreshold(s) ?? s.coverage_status === undefined;
  return s.coverage_status ? s.coverage_status === "complete" : s.coverage_complete;
}

export function unavailable(s?: Stats) {
  return s && !s.evaluated_observation_count && !hasGaps(s) ? "樣本累積中" : "資料不足";
}

export function observationCoverage(s: Stats) {
  if (!publishable(s)) return unavailable(s);
  if (isPartial(s)) return s.coverage_ratio == null ? "部分樣本" : `部分樣本（${percent(s.coverage_ratio, 100)}）`;
  return "完整";
}

export type RateKey = "confirmation_rate" | "invalidation_rate";
export function rate(s: Stats, key: RateKey) {
  return publishable(s) && s[key] != null ? percent(s[key], 100) : unavailable(s);
}

export function difference(a: Stats | undefined, b: Stats | undefined, key: RateKey) {
  if (!a || !b || !publishable(a) || !publishable(b) || a[key] == null || b[key] == null) {
    return unavailable(a) === "樣本累積中" || unavailable(b) === "樣本累積中" ? "樣本累積中" : "資料不足";
  }
  const pp = (a[key] - b[key]) * 100;
  return `${pp > 0 ? "+" : ""}${pp.toFixed(1)} pp`;
}

export function calendarIssue(data: DailyRadarValidationResponse) {
  return (
    data.effective_as_of_date === null ||
    data.calendar_through_date === null ||
    (data.effective_as_of_date !== undefined && data.effective_as_of_date < data.as_of_date)
  );
}

export function cutoffLabel(data: DailyRadarValidationResponse) {
  if (data.effective_as_of_date === null) return `日曆證據不足，統計基準日無法確認，查詢日 ${data.as_of_date}`;
  if (data.effective_as_of_date && data.effective_as_of_date < data.as_of_date)
    return `統計基準日（日曆確認至）${data.effective_as_of_date}，查詢日 ${data.as_of_date}`;
  return `查詢日 ${data.as_of_date}`;
}
