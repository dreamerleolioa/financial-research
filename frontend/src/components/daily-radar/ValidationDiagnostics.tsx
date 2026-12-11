import type { DailyRadarObservationStats } from "../../lib/dailyRadarTypes";
import {
  isPartial,
  lead,
  meansAvailable,
  observationCoverage,
  panel,
  percent,
  rate,
  unavailable,
} from "./ValidationHelpers";

import { distribution, rankDifference, scopes, type ValidationScope } from "./ValidationNarrative";
import { DistributionBar } from "./ValidationOverview";

function Metric({ label, value, helper }: { label: string; value: string; helper: string }) {
  return (
    <div className="min-w-0 border-t border-border-subtle px-4 py-4 md:px-5 lg:border-l lg:border-t-0 lg:first:border-l-0">
      <p className="text-xs font-medium text-text-muted">{label}</p>
      <p className="mt-2 text-xl font-semibold tabular-nums text-text-primary">
        {value}
      </p>
      <p className="mt-1 text-xs leading-relaxed text-text-muted">{helper}</p>
    </div>
  );
}

function Distribution({ stats }: { stats: DailyRadarObservationStats }) {
  const segments = distribution(stats);
  if (!segments)
    return <p className="p-4 text-sm text-text-muted">滿期結果分佈 · {unavailable(stats)}　突破／失效比 —</p>;
  const [confirmed, , invalidated] = segments;
  const ratio = invalidated.count > 0 ? (confirmed.count / invalidated.count).toFixed(1) : null;
  return (
    <section className="space-y-2 border-b border-border-subtle p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">滿期結果分佈</h4>
        <p className="text-sm">突破／失效比 <strong>{ratio ? ratio + "x" : "尚無失效樣本"}</strong></p>
      </div>
      {ratio && <p className="text-xs text-text-muted">每 1 次失敗對應 {ratio} 次成功突破</p>}
      <DistributionBar segments={segments} detailed />
      <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-muted">
        {segments.map(({ label, count, color, fraction }) => (
          <li key={label}>
            <span aria-hidden="true" className={`mr-1 inline-block size-2 rounded-full ${color}`} />
            {label} {percent(fraction, 100)}（{count} 筆）
          </li>
        ))}
      </ul>
    </section>
  );
}

const comparisonCell = "min-w-0 tabular-nums before:block before:text-xs before:font-normal before:text-text-muted before:content-[attr(data-label)] @min-[38rem]:px-3 @min-[38rem]:py-3 @min-[38rem]:text-right @min-[38rem]:before:hidden";

export function ValidationDiagnostics({
  groups,
  scope,
  windowDays,
}: {
  groups?: Record<string, DailyRadarObservationStats>;
  scope: ValidationScope;
  windowDays: number;
}) {
  const focused = groups?.[scope];
  const comparisonScope = scope === "top_5" ? "top_5" : "top_3";
  const priority = scopes[comparisonScope].limit;
  const activeCol = scope === "all_selected" ? 2 : 0;
  const columnNames = [`每日前 ${priority} 檔`, "其餘候選", "全部候選", "優先 − 其餘"];
  const top = groups?.[comparisonScope];
  const remaining = groups?.[scopes[comparisonScope].remaining];
  const basis = (
    <div className="flex flex-wrap items-baseline gap-x-3 gap-y-2 text-xs text-text-secondary">
      <p className="ui-badge">口徑：同檔僅計首次入選（不含重複出現） · 以首次入選當日固定支撐／壓力價判定</p>
      <details>
        <summary className="cursor-pointer font-medium text-accent">? 什麼是突破確認與失效</summary>
        <p className="mt-2 leading-relaxed">連續兩個交易日收盤高於首次壓力價即確認突破。確認前收盤低於首次支撐價即失效，兩者皆未發生則為滿期盤整。</p>
      </details>
    </div>
  );
  if (!groups || !focused) return <>{basis}<p className={panel}>此期間尚無已保存驗證資料。</p></>;
  const rateScope = isPartial(focused) ? observationCoverage(focused) + " · " : "";
  const meansScope = meansAvailable(focused) && !focused.coverage_complete ? (isPartial(focused) ? observationCoverage(focused) + " · " : "部分樣本 · ") : "";
  return (
    <>
      {basis}
      {!focused.evaluated_observation_count && (
        <section className={panel}>
          <h3 className="font-semibold text-text-primary">尚未累積可評估結果</h3>
          <p className="mt-2 text-sm text-text-muted">
            目前沒有可評估的首次觀察樣本。等待期間與缺資料原因列在下方，這不代表策略失敗。
          </p>
        </section>
      )}
      <section className="overflow-hidden rounded-[14px] border border-border bg-surface-raised shadow-panel">
        <div className="border-b border-border-subtle px-4 py-3 md:px-5">
          <h3 className="text-sm font-semibold text-text-primary">
            {scope === "all_selected" ? "全部入池" : `每日${scopes[scope].short}`} · {windowDays} 日觀察
          </h3>
          <p className="mt-1 text-xs text-text-muted">
            {focused.evaluated_observation_count} 筆有效首次觀察，來自 {focused.evaluated_signal_date_count} 個訊號日、
            {focused.evaluated_distinct_symbol_count} 檔股票。
          </p>
        </div>
        <Distribution stats={focused} />
        <div className="grid grid-cols-2 [&>*:nth-child(-n+2)]:border-t-0 lg:grid-cols-4">
          <Metric
            label="突破確認率"
            value={rate(focused, "confirmation_rate")}
            helper={`${rateScope}${focused.evaluated_observation_count} 筆有效首次觀察，連續兩個交易日收盤高於首次壓力價`}
          />
          <Metric
            label="突破前失效率"
            value={rate(focused, "invalidation_rate")}
            helper={`${rateScope}突破確認前，收盤跌破首次支撐價`}
          />
          <Metric
            label="平均提前天數"
            value={meansAvailable(focused) ? lead(focused) : unavailable(focused)}
            helper={`${meansScope}僅計已確認突破，按交易日計算`}
          />
          <Metric
            label="平均等待最大不利波動"
            value={meansAvailable(focused) ? percent(focused.mean_waiting_max_adverse_excursion_pct) : unavailable(focused)}
            helper={`${meansScope}以首次訊號收盤至等待結束期間低點計算`}
          />
        </div>
      </section>
      <section className={panel}>
        <h3 className="font-semibold text-text-primary">優先候選與其餘候選比較</h3>
        <p className="mt-1 text-xs leading-relaxed text-text-muted">
          每日完整名單先排名，再比對驗證結果；缺資料的高排名標的不會被其他股票補位。
        </p>
        <div role="region" aria-label="優先候選比較表" tabIndex={0} className="@container mt-4 max-w-full overflow-x-auto">
          <table className="block w-full text-sm @min-[38rem]:table">
            <caption className="sr-only">
              {windowDays} 交易日的每日前 {priority} 檔、其餘候選、全部候選統計與兩組差值
            </caption>
            <thead className="sr-only @min-[38rem]:not-sr-only">
              <tr className="border-b border-border">
                <th scope="col" className="pb-3 pr-4 text-left font-medium text-text-muted">
                  指標
                </th>
                {columnNames.map((label, i) => (
                  <th scope="col" key={label} className={`px-3 pb-3 text-right font-medium text-text-primary ${i === activeCol ? "bg-accent-soft" : ""}`}>
                    {label}
                    {i === activeCol && <span className="ui-badge ml-1">目前關注</span>}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody className="block @min-[38rem]:table-row-group">
              {[
                {
                  label: "有效首次觀察",
                  value: (s: DailyRadarObservationStats) => String(s.evaluated_observation_count),
                },
                {
                  label: "突破確認率",
                  value: (s: DailyRadarObservationStats) => rate(s, "confirmation_rate"),
                  diff: rankDifference(top, remaining, "confirmation_rate"),
                },
                {
                  label: "突破前失效率",
                  value: (s: DailyRadarObservationStats) => rate(s, "invalidation_rate"),
                  diff: rankDifference(top, remaining, "invalidation_rate"),
                },
                {
                  label: "平均提前天數",
                  value: (s: DailyRadarObservationStats) => meansAvailable(s) ? lead(s) : unavailable(s),
                },
                {
                  label: "平均等待最大不利波動",
                  value: (s: DailyRadarObservationStats) => meansAvailable(s) ? percent(s.mean_waiting_max_adverse_excursion_pct) : unavailable(s),
                },
                {
                  label: "資料完整度",
                  value: observationCoverage,
                },
              ].map((row) => (
                <tr key={row.label} className="grid grid-cols-2 gap-2 border-b border-border-subtle py-2 last:border-b-0 @min-[38rem]:table-row">
                  <th scope="row" className="col-span-2 py-1 text-left font-medium text-text-secondary @min-[38rem]:py-3">
                    {row.label}
                  </th>
                  {[top, remaining, groups.all_selected].map((s, i) => (
                    <td key={i} data-label={columnNames[i]} className={`${comparisonCell} ${i === activeCol ? "bg-accent-soft/50" : ""}`}>
                      {s ? row.value(s) : "資料不足"}
                    </td>
                  ))}
                  <td data-label={columnNames[3]} className={`${comparisonCell} font-semibold ${row.diff?.tone ?? "text-text-muted"}`}>{row.diff?.text ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="mt-3 text-xs leading-relaxed text-text-muted">
          平均值僅反映已取得的有效樣本；資料不足時不顯示整體比率，也不把尚未突破當成失敗。
        </p>
      </section>
    </>
  );
}
