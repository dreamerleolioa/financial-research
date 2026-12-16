import type { DailyRadarPoolComparison, DailyRadarResearchPoolComparison } from "../../lib/dailyRadarTypes";
import { captureShare, drawdownMetric, panel, poolDataGaps, poolGroups, poolMetric, poolPartialLabel, riskPartialLabel, tailMetric } from "./ValidationHelpers";
import { scopes, type NextOpenMode, type ValidationScope } from "./ValidationNarrative";

export function PoolBasis({ windowDays, nextOpen, mode }: { windowDays: number; nextOpen: boolean; mode?: NextOpenMode }) {
  const end = mode === "stop_loss_scenarios" ? `觸及防守位或第 ${windowDays} 日收盤` : `第 ${windowDays} 日收盤`;
  return <p className="ui-badge mt-2 max-w-full">
    口徑：每日全部可比較訊號（含重複入選） · {nextOpen ? "次日開盤" : "訊號日收盤"} → {end}
    {nextOpen && (mode === "cost_scenarios" ? "（不含股息）" : "（含持有期間現金股息）")}
  </p>;
}

export function PoolAssumptions({ comparison, cost, mode }: {
  comparison: DailyRadarPoolComparison; cost?: string; mode?: NextOpenMode;
}) {
  const stop = mode === "stop_loss_scenarios";
  const basis = stop ? "停損退場模擬以訊號日支撐價為防守位，除息時同步下調。開盤跌破按開盤價計，盤中觸及按防守價計，只計至退場當日已取得的股息。"
    : mode === "total_return_scenarios" ? "持有至期末，計入期間現金股息。進場當日開盤已除息的股息不計入。"
    : "股票與大盤採相同期間的價格報酬，不含股息。";
  return (
    <div className="mt-3 space-y-2 text-xs leading-relaxed text-text-muted">
      <p>已觀察可比較樣本中，超越基準機會的入池占比：<strong data-testid="pool-capture-share">{captureShare(comparison)}</strong>。</p>
      <p><strong>計算前提</strong> · {cost == null ? "訊號日收盤起算，未扣交易成本。" : `${basis}股票報酬扣除假設總成本 ${cost}%，大盤維持完整期間的價格報酬。`}</p>
      <details>
        <summary className="cursor-pointer font-medium text-text-secondary">查看完整統計方法與限制</summary>
        <div className="mt-2 space-y-1">
          <p>每日重複入選都會計入，這些是非獨立交易樣本。各組的日期與股票組成可能不同。未入選對照組只含符合基本資格的候選。</p>
          <p>入池占比只涵蓋已觀察且可比較的樣本，非全市場召回率。</p>
          {cost != null && <>
            <p>假設成本非實際費率，扣除的是每筆股票報酬的固定百分點，無法代表個人費用、滑價或成交績效。</p>
            <p>{stop ? "回撤計入已取得股息，觸及防守位後停止追蹤。" : "回撤依次日開盤至期間盤中低點的價格計算。"}回撤未扣成本。最差一成以有效報酬筆數向上取整，至少需 10 筆。</p>
            <p>配對檢定先取兩組都有資料的日期，再比較每日平均超額報酬。它衡量的差值與表格的兩組中位數各有不同。</p>
            <p>區間估計依交易日區塊抽樣，保留重疊天期的相依性。兩組相減時固定假設成本相抵，歷史區間無法保證未來表現。</p>
          </>}
        </div>
      </details>
    </div>
  );
}

export function PoolQuality({ comparison, windowDays, scope }: { comparison: DailyRadarPoolComparison; windowDays: number; scope: ValidationScope }) {
  return (
    <section className={panel}>
      <h3 className="font-semibold text-text-primary">候選池選股與排序品質 · {windowDays} 日</h3>
      <PoolBasis windowDays={windowDays} nextOpen={false} />
      <PoolTable comparison={comparison} scope={scope} />
      <PoolAssumptions comparison={comparison} />
    </section>
  );
}

const poolCell = "min-w-0 p-2 before:mb-1 before:block before:text-xs before:text-text-muted before:content-[attr(data-label)] @min-[38rem]:before:hidden";

export function PoolTable({ comparison, research, scope, mode }: {
  comparison: DailyRadarPoolComparison; research?: DailyRadarResearchPoolComparison; scope: ValidationScope; mode?: NextOpenMode;
}) {
  return (
    <div role="region" aria-label="候選池報酬對照表" tabIndex={0} className="@container mt-4 max-w-full overflow-x-auto">
      <table className="block w-full text-left text-sm @min-[38rem]:table">
        <caption className="sr-only">每日全部可比較訊號的報酬與樣本，關注範圍為{scopes[scope].short}</caption>
        <thead className="sr-only @min-[38rem]:not-sr-only">
          <tr className="border-b border-border text-xs text-text-muted">
            {["樣本組別", "有效樣本", "超越大盤比例", "超額報酬中位數", research ? "下檔風險" : "樣本完整度"].map(label =>
              <th scope="col" key={label} className="p-2 font-medium">{label}</th>)}
          </tr>
        </thead>
        <tbody className="block @min-[38rem]:table-row-group">
          {poolGroups.map(([key, label]) => {
            const stats = comparison[key], risk = research?.[key];
            const focused = key === scopes[scope].pool;
            const partial = poolPartialLabel(stats);
            const riskPartial = riskPartialLabel(risk);
            return (
              <tr key={key} className={`grid grid-cols-2 border-b border-border-subtle align-top tabular-nums last:border-0 @min-[38rem]:table-row ${focused ? "bg-accent-soft" : ""}`}>
                <th scope="row" className="col-span-2 p-2 font-medium">
                  <span className={`block rounded px-1 ${focused ? "bg-accent-soft" : ""}`}>{label}</span>
                  {focused && <span className="ui-badge mt-1">目前關注</span>}
                  {key === "comparable_shadow" && <small className="block text-text-muted">符合基本資格但未進榜</small>}
                  {partial && <small className="mt-1 block text-text-muted">{partial}</small>}
                </th>
                <td className={poolCell} data-label="有效樣本">
                  {stats.evaluated_count}／{stats.sample_count}
                  <small className="block text-text-muted">訊號日／股票數 {stats.signal_date_count}／{stats.distinct_symbol_count}</small>
                </td>
                <td className={poolCell} data-label="超越大盤比例">{poolMetric(stats, stats.positive_excess_rate, true)}</td>
                <td className={poolCell} data-label="超額報酬中位數">
                  <span>{poolMetric(stats, stats.median_excess_return_pct)}</span>
                  {risk && <small className="block text-text-muted">{mode === "cost_scenarios" ? "價格報酬" : "總報酬"} <span>{poolMetric(stats, risk.median_return_pct)}</span></small>}
                </td>
                <td className={poolCell} data-label={risk ? "下檔風險" : "樣本完整度"}>
                  {risk ? <>
                    <p>中位回撤 <span>{drawdownMetric(risk, risk.median_adverse_excursion_pct)}</span></p>
                    {riskPartial && <small className="block text-text-muted">{riskPartial}</small>}
                    <p>最差 10% 平均 <span>{tailMetric(risk)}</span></p>
                    {mode === "stop_loss_scenarios" && <p>觸及停損比例 {poolMetric(stats, risk.stop_triggered_rate, true)}</p>}
                    <small className="block text-text-muted">期間最深跌幅 <span>{drawdownMetric(risk, risk.worst_adverse_excursion_pct)}</span></small>
                  </> : <>未滿期 {stats.immature_count}／事件排除 {stats.excluded_event_count ?? "—"}／異常缺漏 {poolDataGaps(stats)}</>}
                </td>
              </tr>
            );
          })}
        </tbody>
      </table>
    </div>
  );
}
