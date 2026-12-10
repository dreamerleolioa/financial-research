import { PoolTable, coverageThresholdReason, poolDataGaps, poolGroups } from "./PoolQuality";
import type { DailyRadarResearchComparison, DailyRadarResearchConfidence } from "../../lib/dailyRadarTypes";

const percent = (value: number | null, rate = false) =>
  value == null ? "資料不足或尚待累積" : `${(value * (rate ? 100 : 1)).toFixed(1)}%`;
const reasons: Record<string, string> = {
  missing_entry_open: "缺少股票次日開盤價",
  missing_benchmark_entry_open: "缺少大盤次日開盤價",
  price_basis_mismatch: "價格口徑不一致",
  research_basis_mismatch: "保存結果口徑不一致",
  price_provenance_missing: "價格來源不明",
  corporate_action_provenance_missing: "除權息資料待確認",
  stock_split_in_window: "期間包含拆併股，暫不比較",
  conflicting_price_records: "價格紀錄衝突",
  stock_distribution_in_window: "期間包含除權配股",
  cash_reduction_in_window: "期間包含現金減資",
  target_session_suspended: "目標交易日停牌",
  trading_terminated_in_window: "期間終止交易",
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
const confidenceLabels = {
  insufficient_blocks: "樣本不足",
  incomplete_coverage: "比較資料不足",
  calendar_missing: "交易日資料不足",
  sparse_comparable_dates: "可配對日期不足",
  estimated: "已取得估計區間",
  strategy_unknown: "策略版本不完整",
};

const coverageLabels = { complete: "完整", partial: "部分樣本（≥85% 可參考）", insufficient: "資料不足" };

function confidenceProgress(ci: DailyRadarResearchConfidence) {
  if (ci.status === "incomplete_coverage" || (ci.status === "strategy_unknown" && !ci.coverage_basis)) {
    return "配對日期與完整區塊尚無法確認";
  }
  if (ci.status === "calendar_missing" || ci.effective_block_count === null) {
    return `${ci.paired_date_count} 個配對日期，完整日期區塊無法判定`;
  }
  return `已累積 ${ci.effective_block_count} / ${ci.minimum_blocks} 個完整日期區塊，${ci.paired_date_count} 個配對日期`;
}

export function ResearchPoolQuality({
  comparison,
  windowDays,
  cost,
  onCostChange,
}: {
  comparison: DailyRadarResearchComparison;
  windowDays: number;
  cost: string;
  onCostChange: (cost: string) => void;
}) {
  const report = comparison.cost_scenarios[cost];
  const costSelector = (
    <label className="mt-3 block text-xs font-medium text-text-muted">
      假設總成本
      <select
        value={cost}
        onChange={(e) => onCostChange(e.target.value)}
        className="ml-3 min-h-10 rounded-[8px] border border-border bg-surface px-3 text-sm text-text-primary"
      >
        {["0", "0.5", "1"].map((value) => (
          <option key={value} value={value}>
            {value}%
          </option>
        ))}
      </select>
    </label>
  );
  if (!report)
    return (
      <section>
        {costSelector}
        <p>此成本情境尚無已保存研究資料。</p>
      </section>
    );
  const { confidence: ci, selected } = report;
  const coverageStatus =
    selected.coverage_status ??
    (selected.coverage_complete && selected.evaluated_count > 0 ? "complete" : "insufficient");
  const blockProgress = confidenceProgress(ci);
  return (
    <section
      data-testid="research-pool-quality"
      className="rounded-[14px] border border-border bg-surface-raised p-4 shadow-panel md:p-5"
    >
      <h3 className="font-semibold text-text-primary">候選池選股與排序品質 · {windowDays} 日 · 次日開盤</h3>
      <p className="mt-2 text-xs leading-relaxed text-text-muted">
        從訊號後下一個交易日開盤，計算到第 {windowDays} 個交易日收盤；股票與大盤使用相同期間。
        價格報酬不含股息，並非實際成交績效。股票報酬扣除下方假設成本，大盤維持未扣成本的價格報酬。
      </p>
      {costSelector}
      <p className="mt-1 text-xs text-text-muted">
        每筆價格報酬扣除 {cost} 個百分點，用於成本敏感度比較，並非你的實際費率。
      </p>
      {!comparison.last_evaluated_date && (
        <p className="mt-3 text-sm text-text-secondary">
          尚未保存次日開盤驗證結果。需要驗證排程完成，或等待窗口滿期後才有數字。
        </p>
      )}
      <section
        aria-label="樣本覆蓋與累積進度"
        className="mt-4 rounded-lg border border-border-subtle p-3 text-xs text-text-secondary"
      >
        <h4 className="font-semibold">樣本覆蓋與累積進度</h4>
        <div className="mt-2 flex flex-wrap items-center gap-2">
          <span>
            全部入池有效覆蓋率 {selected.coverage_ratio == null ? "—" : percent(selected.coverage_ratio, true)}
          </span>
          <span className="ui-badge">
            {coverageStatus === "insufficient"
              ? (coverageThresholdReason(selected) ?? coverageLabels.insufficient)
              : coverageLabels[coverageStatus]}
          </span>
        </div>
        <p className="mt-2">
          未滿期 {selected.immature_count} 筆 · 事件排除 {selected.excluded_event_count ?? "—"} 筆 · 異常缺漏{" "}
          {poolDataGaps(selected)} 筆
        </p>
      </section>
      <PoolTable comparison={report} research={report} />
      <p className="mt-2 text-xs text-text-muted md:hidden">表格可左右滑動，查看完整指標。</p>
      <p className="mt-3 text-xs leading-relaxed text-text-muted">
        跌幅相對次日開盤價計算，涵蓋期間盤中低點，未扣成本；最差一成平均採向上取整，至少需 10 筆有效樣本。
        每日重複訊號是觀察樣本，不能當成獨立交易。表格各組日期與股票組成可能不同。
      </p>
      <p className="mt-2 text-xs text-text-muted">
        已觀察可比較樣本中，超越基準機會的入池占比：
        {percent(report.observed_positive_capture_share, true)}。此占比涵蓋已觀察樣本，非全市場召回率。
      </p>
      <section
        aria-label="比較可信度"
        data-testid="research-confidence"
        className="mt-4 border-t border-border-subtle pt-3 text-xs leading-relaxed text-text-muted"
      >
        <p className="font-medium text-text-secondary">入池與未入選比較的可信度：{confidenceLabels[ci.status]}</p>
        {ci.effective_block_count != null &&
          ci.minimum_blocks > 0 &&
          ci.status !== "incomplete_coverage" &&
          ci.status !== "calendar_missing" &&
          (ci.status !== "strategy_unknown" || ci.coverage_basis) && (
            <progress
              aria-label="完整日期區塊累積進度"
              value={ci.effective_block_count}
              max={ci.minimum_blocks}
              className="mt-2 h-2 w-full accent-accent"
            />
          )}
        <p>
          取兩組皆有資料的日期，以入池組減去未入選組的每日平均超額報酬。{blockProgress}。每區塊 {ci.block_trading_days}{" "}
          個交易日。
        </p>
        {ci.coverage_basis === "partial" && <p>基於部分已覆蓋樣本（≥85%）</p>}
        {ci.mean_difference_pct != null && <p>目前每日平均超額差（點估計）：{percent(ci.mean_difference_pct)}</p>}
        {ci.status === "insufficient_blocks" && (
          <p>達 {ci.minimum_blocks} 個完整日期區塊且配對日期覆蓋率達 80% 後，才估計 95% 區間。</p>
        )}
        {ci.status === "estimated" && (
          <p>
            95% 估計區間：{percent(ci.lower_pct)} ～ {percent(ci.upper_pct)}。{intervalMeaning(ci)}
          </p>
        )}
        <p>估計採日期區塊抽樣，保留重疊窗口的相依性；固定總成本在兩組差值中抵銷。估計區間不保證未來表現。</p>
      </section>
    </section>
  );
}

function intervalMeaning(ci: DailyRadarResearchConfidence) {
  if (ci.lower_pct == null || ci.upper_pct == null) return "區間資料不足。";
  if (ci.lower_pct > 0) return "整段區間高於 0，入池組的平均超額報酬較高。";
  if (ci.upper_pct < 0) return "整段區間低於 0，未入選組的平均超額報酬較高。";
  return "區間包含 0，尚無明確優勢證據。";
}

export function ResearchAudit({ comparison, cost }: { comparison: DailyRadarResearchComparison; cost: string }) {
  const report = comparison.cost_scenarios[cost];
  if (!report) return <p>此成本情境尚無已保存研究資料。</p>;
  return (
    <section className="mt-4 text-xs text-text-muted">
      <h4 className="font-semibold">缺資料原因與結果版本 · 次日開盤 · 假設成本 {cost}%</h4>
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
