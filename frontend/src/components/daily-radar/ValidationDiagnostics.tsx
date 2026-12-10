import type { DailyRadarObservationStats } from "../../lib/dailyRadarTypes";
import {
  difference,
  isPartial,
  lead,
  observationCoverage,
  panel,
  percent,
  publishable,
  rate,
  unavailable,
} from "./ValidationHelpers";

function Metric({ label, value, helper, testId }: { label: string; value: string; helper: string; testId?: string }) {
  return (
    <div className="min-w-0 border-t border-border-subtle px-4 py-4 md:px-5 lg:border-l lg:border-t-0 lg:first:border-l-0">
      <p className="text-xs font-medium text-text-faint">{label}</p>
      <p data-testid={testId} className="mt-2 text-xl font-semibold tabular-nums text-text-primary">
        {value}
      </p>
      <p className="mt-1 text-xs leading-relaxed text-text-muted">{helper}</p>
    </div>
  );
}

function Distribution({ stats }: { stats: DailyRadarObservationStats }) {
  const n = stats.evaluated_observation_count;
  // The API emits a sparse Counter. An absent category is empty only when all evaluated outcomes reconcile.
  const segments = [
    { label: "突破確認", count: stats.status_counts.confirmed ?? 0, color: "bg-positive" },
    { label: "滿期盤整未表態", count: stats.status_counts.unconfirmed ?? 0, color: "bg-border" },
    { label: "突破前失效", count: stats.status_counts.invalidated ?? 0, color: "bg-negative" },
  ];
  const complete =
    segments.every(({ count }) => Number.isInteger(count) && count >= 0) &&
    segments.reduce((total, { count }) => total + count, 0) === n;
  if (!publishable(stats) || !complete)
    return (
      <p className="p-4 text-sm text-text-muted">
        滿期結果分佈 · {complete ? unavailable(stats) : "資料不足"}　突破／失效比 —
      </p>
    );
  const labels = segments.map(({ label, count }) => `${label} ${percent(count / n, 100)}`);
  return (
    <section className="border-b border-border-subtle p-4">
      <div className="flex flex-wrap items-center justify-between gap-2">
        <h4 className="text-sm font-semibold">滿期結果分佈</h4>
        <p className="text-sm">
          突破／失效比{" "}
          <strong>
            {segments[2].count > 0 ? `${(segments[0].count / segments[2].count).toFixed(1)}x` : "尚無失效樣本"}
          </strong>
        </p>
      </div>
      <div
        role="img"
        aria-label={`滿期結果分佈：${labels.join("、")}`}
        className="mt-3 flex h-3 overflow-hidden rounded-full"
      >
        {segments.map(({ label, count, color }) => (
          <span key={label} className={color} style={{ width: `${(100 * count) / n}%` }} />
        ))}
      </div>
      <ul className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-muted">
        {segments.map(({ label, count, color }, i) => (
          <li key={label}>
            <span aria-hidden="true" className={`mr-1 inline-block size-2 rounded-full ${color}`} />
            {labels[i]}（{count} 筆）
          </li>
        ))}
      </ul>
    </section>
  );
}

export function ValidationDiagnostics({
  groups,
  priority,
  windowDays,
}: {
  groups?: Record<string, DailyRadarObservationStats>;
  priority: number;
  windowDays: number;
}) {
  const focused = groups?.[`top_${priority}`];
  if (!groups || !focused) return <section className={panel}>此期間尚無已保存驗證資料。</section>;
  const remaining = groups[`remaining_after_${priority}`];
  const rateScope = isPartial(focused) ? `${observationCoverage(focused)} · ` : "";
  return (
    <>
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
            每日前 {priority} 檔 · {windowDays} 日觀察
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
            testId="confirmation-rate"
          />
          <Metric
            label="突破前失效率"
            value={rate(focused, "invalidation_rate")}
            helper={`${rateScope}突破確認前，收盤跌破首次支撐價`}
          />
          <Metric
            label="平均提前天數"
            value={lead(focused)}
            helper={`${focused.coverage_complete ? "" : "部分樣本 · "}僅計已確認突破，按交易日計算`}
          />
          <Metric
            label="平均等待最大不利波動"
            value={percent(focused.mean_waiting_max_adverse_excursion_pct)}
            helper={`${focused.coverage_complete ? "" : "部分樣本 · "}以首次訊號收盤至等待結束期間低點計算`}
          />
        </div>
      </section>
      <section className={panel}>
        <h3 className="font-semibold text-text-primary">優先候選與其餘候選比較</h3>
        <p className="mt-1 text-xs leading-relaxed text-text-muted">
          每日完整名單先排名，再比對驗證結果；缺資料的高排名標的不會被其他股票補位。
        </p>
        <div className="mt-4 overflow-x-auto">
          <table className="w-full min-w-[540px] text-sm">
            <caption className="sr-only">
              {windowDays} 交易日的每日前 {priority} 檔、其餘候選、全部候選統計與兩組差值
            </caption>
            <thead>
              <tr className="border-b border-border">
                <th scope="col" className="pb-3 pr-4 text-left font-medium text-text-muted">
                  指標
                </th>
                {[`每日前 ${priority} 檔`, "其餘候選", "全部候選", "優先 − 其餘"].map((label) => (
                  <th scope="col" key={label} className="px-3 pb-3 text-right font-medium text-text-primary">
                    {label}
                  </th>
                ))}
              </tr>
            </thead>
            <tbody>
              {[
                {
                  label: "有效首次觀察",
                  value: (s: DailyRadarObservationStats) => String(s.evaluated_observation_count),
                },
                {
                  label: "突破確認率",
                  value: (s: DailyRadarObservationStats) => rate(s, "confirmation_rate"),
                  diff: difference(focused, remaining, "confirmation_rate"),
                },
                {
                  label: "突破前失效率",
                  value: (s: DailyRadarObservationStats) => rate(s, "invalidation_rate"),
                  diff: difference(focused, remaining, "invalidation_rate"),
                },
                {
                  label: "平均提前天數",
                  value: (s: DailyRadarObservationStats) => lead(s),
                },
                {
                  label: "平均等待最大不利波動",
                  value: (s: DailyRadarObservationStats) => percent(s.mean_waiting_max_adverse_excursion_pct),
                },
                {
                  label: "資料完整度",
                  value: observationCoverage,
                },
              ].map((row) => (
                <tr key={row.label} className="border-b border-border-subtle last:border-b-0">
                  <th scope="row" className="py-3 pr-4 text-left font-normal text-text-muted">
                    {row.label}
                  </th>
                  {[focused, remaining, groups.all_selected].map((s, i) => (
                    <td key={i} className="px-3 py-3 text-right tabular-nums text-text-primary">
                      {s ? row.value(s) : "資料不足"}
                    </td>
                  ))}
                  <td className="px-3 py-3 text-right font-semibold text-accent">{row.diff ?? "—"}</td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
        <p className="mt-3 text-xs text-text-faint sm:hidden">左右滑動表格，可查看其餘與全部候選。</p>
        <p className="mt-3 text-xs leading-relaxed text-text-faint">
          平均值僅反映已取得的有效樣本；資料不足時不顯示整體比率，也不把尚未突破當成失敗。
        </p>
      </section>
    </>
  );
}
