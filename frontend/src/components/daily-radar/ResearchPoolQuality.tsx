import type { DailyRadarResearchComparison } from "../../lib/dailyRadarTypes";
import { PoolAssumptions, PoolBasis, PoolTable } from "./PoolQuality";
import { coveragePercent, drawdownMetric, marketEventReasons, panel, percent, poolDataGaps, poolGroups,
  poolMetric, poolPartialLabel, poolUnavailable, riskPartialLabel, tailMetric } from "./ValidationHelpers";
import { confidenceProgress, confidenceVerdict, nextOpenModes, scopes, type NextOpenMode, type ValidationScope } from "./ValidationNarrative";

const reasons: Record<string, string> = {
  missing_entry_open: "缺少股票次日開盤價",
  missing_benchmark_entry_open: "缺少大盤次日開盤價",
  price_basis_mismatch: "價格口徑不一致",
  research_basis_mismatch: "保存結果口徑不一致",
  reference_missing: "缺少有效防守價",
  stop_basis_mismatch: "防守價尺度不一致",
  missing_stop_simulation_bars: "缺少停損回放日線",
  missing_stop_dividend_dates: "缺少可核對的除息日期或金額",
  missing_total_return_dividend_dates: "缺少可核對的持有期間除息日期或金額",
  price_provenance_missing: "價格來源不明",
  corporate_action_provenance_missing: "除權息資料待確認",
  ...marketEventReasons,
  conflicting_price_records: "價格紀錄衝突",
  official_calendar_unavailable: "缺少官方交易日曆",
  historical_window_calendar_mismatch: "歷史窗口與交易日曆不一致",
  validation_input_unverified: "驗證輸入資料未確認",
  invalid_research_ohlc: "價格資料無效",
  missing_future_price: "缺少後續股票行情",
  missing_benchmark: "缺少大盤交易日資料",
  window_not_mature: "尚未滿期",
  missing_outcome: "尚未保存驗證結果",
  missing_return_metric: "報酬資料不足",
  missing_risk_metric: "跌幅資料不足",
  signal_date_missing: "訊號日期不明",
  future_signal_date: "訊號日期尚未到達",
};
type ResearchSelection = {
  comparison: DailyRadarResearchComparison; cost: string; mode: NextOpenMode; scope: ValidationScope;
};

export function NextOpenComparison({ comparison, cost, scope, mode }: ResearchSelection) {
  return (
    <section data-testid="next-open-comparison" aria-label="次日開盤三種口徑對照" className="space-y-2">
      <p className="text-xs text-text-secondary">{scopes[scope].short} · 假設總成本 {cost}% · 各口徑依可用樣本分別統計</p>
      <div className="grid gap-2 md:grid-cols-3">
        {nextOpenModes.map(([key, label]) => {
          const stats = comparison[key]?.[cost]?.[scopes[scope].pool];
          const unavailable = poolUnavailable(stats);
          return (
            <section key={key} className={`min-w-0 rounded-xl border p-3 text-xs ${key === mode
              ? "border-accent bg-accent-soft" : "border-border bg-surface-raised"}`}>
              <h4 className="font-semibold text-text-primary">{label}</h4>
              {!stats || unavailable ? <p className="mt-2 text-text-muted">{unavailable}</p> : <>
                <p className="mt-1 text-text-muted">{stats.evaluated_count} 筆有效 · {poolPartialLabel(stats) ?? "完整覆蓋"}</p>
                <dl className="mt-2 space-y-1.5 tabular-nums text-text-secondary">
                  <div className="flex flex-wrap justify-between gap-1"><dt>超額報酬中位數</dt><dd className="font-semibold">{poolMetric(stats, stats.median_excess_return_pct)}</dd></div>
                  <div className="flex flex-wrap justify-between gap-1"><dt>總報酬中位數</dt><dd>{poolMetric(stats, stats.median_return_pct)}</dd></div>
                  <div className="flex flex-wrap justify-between gap-1"><dt>最差 10% 平均</dt><dd>{tailMetric(stats)}</dd></div>
                  <div className="flex flex-wrap justify-between gap-1"><dt>中位回撤</dt><dd>{drawdownMetric(stats, stats.median_adverse_excursion_pct)}</dd></div>
                  {key === "stop_loss_scenarios" && <div className="flex flex-wrap justify-between gap-1">
                    <dt>觸及停損比例</dt><dd>{poolMetric(stats, stats.stop_triggered_rate, true)}</dd>
                  </div>}
                </dl>
              </>}
            </section>
          );
        })}
      </div>
    </section>
  );
}

export function ResearchPoolQuality({ comparison, windowDays, cost, scope, mode }: ResearchSelection & { windowDays: number }) {
  const report = comparison[mode]?.[cost];
  if (!report) return <p className={panel}>假設總成本 {cost}% · 此成本情境尚無已保存研究資料。</p>;
  const { confidence: ci } = report;
  const stats = report[scopes[scope].pool];
  const riskPartial = riskPartialLabel(stats);
  const coverage = poolUnavailable(stats) ?? (stats.coverage_status === "partial" ? "部分樣本（≥85% 可參考）" : "完整");
  return (
    <section data-testid="research-pool-quality" className={panel}>
      <h3 className="font-semibold text-text-primary">候選池選股與排序品質 · {windowDays} 日 · 次日開盤</h3>
      <PoolBasis windowDays={windowDays} nextOpen mode={mode} />
      <p className="mt-2 text-xs text-text-secondary">假設總成本 {cost}% · 可在上方進階口徑切換</p>
      {!comparison.last_evaluated_date && <p className="mt-3 text-sm text-text-secondary">
        尚未保存次日開盤驗證結果。需要驗證排程完成，或等待窗口滿期後才有數字。
      </p>}
      <section aria-label="樣本覆蓋與累積進度" className="mt-4 rounded-lg border border-border-subtle p-3 text-xs text-text-secondary">
        <h4 className="font-semibold">樣本覆蓋與累積進度</h4>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span>{scopes[scope].short}有效覆蓋率 {coveragePercent(stats.evaluated_count, stats)}</span>
          <span className="ui-badge">{coverage}</span>
          {riskPartial && <span>{riskPartial}</span>}
        </div>
        <p className="mt-2">未滿期 {stats.immature_count} 筆 · 事件排除 {stats.excluded_event_count ?? "—"} 筆 · 異常缺漏 {poolDataGaps(stats)} 筆</p>
      </section>
      <PoolTable comparison={report} research={report} scope={scope} mode={mode} />
      <PoolAssumptions comparison={report} cost={cost} mode={mode} />
      <section aria-label="比較可信度" data-testid="research-confidence"
        className="mt-4 space-y-2 border-t border-border-subtle pt-3 text-xs leading-relaxed text-text-muted">
        <h4 className="text-sm font-semibold text-text-primary">入池比未入選強，是穩定優勢還是短期巧合？</h4>
        <p className="font-medium text-text-secondary">{confidenceVerdict(ci)}</p>
        {ci.effective_block_count != null && ci.minimum_blocks > 0 && ci.status !== "incomplete_coverage" &&
          ci.status !== "calendar_missing" && (ci.status !== "strategy_unknown" || ci.coverage_basis) &&
          <progress aria-label="完整日期區塊累積進度" value={ci.effective_block_count} max={ci.minimum_blocks}
            className="h-2 w-full accent-accent" />}
        <p>{confidenceProgress(ci)}。每區塊 {ci.block_trading_days} 個交易日。</p>
        {ci.coverage_basis === "partial" && <p>基於部分已覆蓋樣本（≥85%）</p>}
        {ci.mean_difference_pct != null && <p>目前每日平均超額差（點估計）：{percent(ci.mean_difference_pct)}</p>}
        {ci.status === "insufficient_blocks" && <p>達 {ci.minimum_blocks} 個完整日期區塊且配對日期覆蓋率達 80% 後，才估計 95% 區間。</p>}
        {ci.status === "estimated" && ci.lower_pct != null && ci.upper_pct != null &&
          <p>95% 估計區間：{percent(ci.lower_pct)} ～ {percent(ci.upper_pct)}</p>}
      </section>
    </section>
  );
}

export function ResearchAudit({ comparison, cost, mode }: Omit<ResearchSelection, "scope">) {
  const report = comparison[mode]?.[cost];
  if (!report) return <p>此成本情境尚無已保存研究資料。</p>;
  return (
    <section className="mt-4 text-xs text-text-muted">
      <h4 className="font-semibold">缺資料原因與結果版本 · 次日開盤 · 假設成本 {cost}% · {nextOpenModes.find(([key]) => key === mode)?.[1]}</h4>
      {poolGroups.map(([key, label]) => (
        <div key={key} className="mt-2">
          <p>
            {label} · 未滿期 {report[key].immature_count}／事件排除 {report[key].excluded_event_count ?? "—"}／異常缺漏{" "}
            {poolDataGaps(report[key])}
          </p>
          <p>
            {Object.entries(report[key].missing_reasons)
              .map(([reason, count]) => `${reasons[reason] ?? "其他資料待確認"} ${count} 筆`)
              .join("；") || "沒有缺資料紀錄"}
          </p>
        </div>
      ))}
      <p className="mt-2">
        已保存驗證日期：{comparison.last_evaluated_date ?? "尚未保存"}；版本：{comparison.validation_version}。
      </p>
      <p>
        基準：{report.selected.benchmark_symbols.join("、") || "待確認"}；未入選基準：
        {report.comparable_shadow.benchmark_symbols.join("、") || "待確認"}。
      </p>
      <p>交易日資料涵蓋至：{comparison.calendar_through_date ?? "交易日證據不足，缺結果無法判定是否滿期"}。</p>
    </section>
  );
}
