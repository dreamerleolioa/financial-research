import type { RefObject } from "react";
import type { DailyRadarValidationCohort, DailyRadarValidationResponse } from "../../lib/dailyRadarTypes";
import { ResearchAudit } from "./ResearchPoolQuality";
import { cutoffLabel, gapCount, marketEventReasons, panel } from "./ValidationHelpers";

import { scopes, type NextOpenMode, type ValidationScope } from "./ValidationNarrative";

const reasonLabels: Record<string, string> = {
  ...marketEventReasons,
  candidate_history_gap_or_invalid_ohlc: "股價歷史缺漏或價格無效",
  reference_date_unknown_or_stale: "參考價格日期不明或落後",
  reference_missing_or_invalid: "缺少有效支撐／壓力參考",
  origin_unknown: "首次觀察紀錄不足",
  origin_date_invalid: "首次觀察日期無效",
  window_not_mature: "未取得完整觀察窗口",
  insufficient_forward_trading_days: "未取得完整後續交易日",
  stale_candidate_price: "訊號價格日期落後",
  missing_candidate_price: "缺少訊號價格",
};

export function ValidationAudit({
  data,
  cohort,
  scope,
  windowDays,
  cost,
  mode,
  auditRef,
}: {
  data: DailyRadarValidationResponse;
  cohort?: DailyRadarValidationCohort;
  scope: ValidationScope;
  windowDays: number;
  cost: string;
  mode: NextOpenMode;
  auditRef: RefObject<HTMLDetailsElement | null>;
}) {
  const focused = cohort?.windows[windowDays]?.[scope];
  const research = cohort?.research_pool_comparison?.[windowDays];
  const historical = cohort?.pool_comparison?.[windowDays];
  return (
    <details ref={auditRef} className={`${panel} scroll-mt-16 lg:scroll-mt-2`}>
      <summary className="cursor-pointer font-semibold">資料健康與稽核明細</summary>
      <dl className="mt-4 grid gap-3 text-xs text-text-muted sm:grid-cols-2">
        <div>
          <dt>樣本範圍（最近 {data.lookback_days} 日）</dt>
          <dd className="mt-1 tabular-nums text-text-secondary">
            {data.sample_start_date} ～ {data.sample_end_date}
          </dd>
        </div>
        <div>
          <dt>最後已保存驗證日期</dt>
          <dd className="mt-1 tabular-nums text-text-secondary">{data.last_evaluated_date ?? "尚未保存驗證結果"}</dd>
        </div>
        <div>
          <dt>統計截止日</dt>
          <dd className="mt-1 tabular-nums text-text-secondary">{cutoffLabel(data)}</dd>
        </div>
        <div>
          <dt>交易日資料涵蓋至</dt>
          <dd className="mt-1 tabular-nums text-text-secondary">
            {data.calendar_through_date ?? "交易日資料不足，無法判定未計算樣本是否滿期"}
          </dd>
        </div>
      </dl>
      {focused && (
        <section className="mt-5">
          <h3 className="font-semibold text-text-primary">{scopes[scope].short}的樣本完整度</h3>
          <dl className="mt-4 grid grid-cols-2 gap-x-4 gap-y-4 text-xs sm:grid-cols-3">
            {[
              ["資料尚未涵蓋完整觀察期", focused.immature_observation_count],
              ["尚未計算突破診斷", focused.missing_diagnostic_count],
              ["缺少已保存驗證結果", focused.missing_outcome_count],
              ["重複觀察（不重算）", focused.excluded_repeat_count],
              ["合法市場事件排除（拆股／減資／停牌／下市）", focused.excluded_event_count ?? "—"],
              ["異常缺漏", gapCount(focused)],
              ["滿期仍未突破", focused.status_counts.unconfirmed ?? 0],
              ["首次入選時已突破", focused.status_counts.already_broken_out ?? 0],
              ["首次入選時已跌破支撐", focused.status_counts.already_invalidated ?? 0],
            ].map(([label, count]) => (
              <div key={label}>
                <dt className="leading-relaxed text-text-muted">{label}</dt>
                <dd className="mt-1 text-base font-semibold tabular-nums text-text-primary">{count}</dd>
              </div>
            ))}
          </dl>
          {!focused.ranking_pool_complete && (
            <p className="mt-4 text-sm text-text-muted">當日完整排名名單不足，因此暫不顯示比率。</p>
          )}
          {Object.keys(focused.missing_reasons).length > 0 && (
            <details className="mt-4 border-t border-border-subtle pt-3">
              <summary className="min-h-10 cursor-pointer text-sm text-text-secondary">查看資料不足原因</summary>
              <ul className="space-y-2 text-xs text-text-muted">
                {Object.entries(focused.missing_reasons).map(([reason, count]) => (
                  <li key={reason} className="break-words">
                    {reasonLabels[reason] ?? "其他資料待確認"}：{count} 筆
                  </li>
                ))}
              </ul>
            </details>
          )}
        </section>
      )}
      {research && <ResearchAudit comparison={research} cost={cost} mode={mode} />}
      {historical && (
        <p className="mt-3 text-xs text-text-muted">
          訊號日收盤口徑 · 入池基準：{historical.selected.benchmark_symbols.join("、") || "待確認"}； 未入選基準：
          {historical.comparable_shadow.benchmark_symbols.join("、") || "待確認"}。
        </p>
      )}
      <h4 className="mt-5 text-sm font-semibold">如何解讀這些結果</h4>
      <ul className="mt-2 space-y-2 text-xs leading-relaxed text-text-muted">
        <li>同一股票、同一策略版本，只計可取得公開歷史中的首次入選；之後重複出現不增加有效樣本。</li>
        <li>固定使用首次入選的支撐與壓力價。連續兩日收盤高於壓力才確認突破；確認前收盤跌破支撐，才算突破前失效。</li>
        <li>平均提前天數僅計已突破樣本；平均等待最大不利波動包含有效樣本等待至突破、失效或觀察期結束的低點。</li>
        <li>這些統計衡量觀察機會與等待風險；舊驗證若缺少突破診斷，會顯示尚未計算。</li>
      </ul>
      {cohort && (
        <dl className="mt-4 grid gap-2 border-t border-border-subtle pt-3 text-xs sm:grid-cols-2">
          {Object.entries(cohort.strategy).map(([key, value]) => (
            <div key={key}>
              <dt className="text-text-muted">
                {(
                  {
                    scoring_version: "評分版本",
                    rule_version: "規則版本",
                    config_version: "設定版本",
                    selection_version: "選股版本",
                  } as Record<string, string>
                )[key] ?? key}
              </dt>
              <dd className="mt-1 break-all text-text-muted">{value}</dd>
            </div>
          ))}
        </dl>
      )}
      <p className="mt-3 text-xs text-text-muted">突破診斷版本：{data.diagnostic_version}</p>
    </details>
  );
}
