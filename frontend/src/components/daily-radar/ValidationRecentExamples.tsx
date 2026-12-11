import { useState } from "react";
import { Link } from "react-router-dom";
import { formatBucketLabel } from "../../features/daily-radar/presentation";
import type { DailyRadarValidationExample } from "../../lib/dailyRadarTypes";
import { panel, percent } from "./ValidationHelpers";
import { adjustCostReturn, scopes, type ReturnBasis, type ValidationScope } from "./ValidationNarrative";

const outcomes = {
  confirmed: { label: "確認突破", style: "bg-positive/10 text-positive" },
  invalidated: { label: "先跌破支撐", style: "bg-negative/10 text-negative" },
  unconfirmed: { label: "滿期盤整", style: "bg-surface text-text-secondary" },
};

export function ValidationRecentExamples({ examples, windowDays, scope, activeBasis, cost, immatureCount, calendarGap }: {
  examples?: DailyRadarValidationExample[]; windowDays: number; scope: ValidationScope; activeBasis: ReturnBasis; cost: string;
  immatureCount?: number; calendarGap?: boolean;
}) {
  const [expanded, setExpanded] = useState(false);
  const filtered = examples?.filter(ex => ex.daily_rank <= scopes[scope].limit) ?? [];
  const exampleCost = activeBasis === "next_open" ? Number(cost) : 0;
  return (
    <section aria-label="近期結案實例" className={panel}>
      <h3 className="font-semibold text-text-primary">近期結案實例 · {scopes[scope].short} · {windowDays} 日</h3>
      {!filtered.length ? (
        <p className="mt-3 text-sm text-text-muted">
          此觀察天期與範圍目前沒有可顯示的結案實例。
          {!calendarGap && (immatureCount ?? 0) > 0 && `另有 ${immatureCount} 筆首次觀察尚未滿期，將於滿期並完成驗證後顯示。`}
        </p>
      ) : <>
        <p className="mt-1 text-xs leading-relaxed text-text-muted">
          依首次入選日由近到遠排列。{activeBasis === "next_open"
            ? `價格與超額報酬均從次日開盤起算，假設總成本 ${cost}%。`
            : "個股實例僅保存次日開盤報酬，此處另列該口徑的未扣成本數值。"}
        </p>
        <ul className="mt-3 grid gap-2 lg:grid-cols-2">
          {(expanded ? filtered : filtered.slice(0, 8)).map(ex => (
            <li key={`${ex.signal_date}:${ex.symbol}`} className="min-w-0 space-y-2 rounded-lg border border-border-subtle bg-surface p-3 text-xs">
              <div className="flex flex-wrap items-center gap-2">
                <span className="ui-badge tabular-nums">#{ex.daily_rank}</span>
                <Link to={`/analyze?symbol=${encodeURIComponent(ex.symbol)}`}
                  className="min-w-0 break-words text-sm font-semibold text-accent underline underline-offset-2">
                  {ex.name} <span className="break-all">{ex.symbol}</span>
                </Link>
                <span className={`ui-badge ml-auto ${outcomes[ex.status].style}`}>{outcomes[ex.status].label}</span>
              </div>
              <p className="text-text-muted">入選日 {ex.signal_date} · {formatBucketLabel(ex.primary_bucket)}</p>
              <p>固定支撐 {ex.support_reference != null && ex.support_reference > 0 ? ex.support_reference : "—"} ／
                固定壓力 {ex.resistance_reference != null && ex.resistance_reference > 0 ? ex.resistance_reference : "—"}</p>
              <p>{ex.status === "confirmed" && ex.lead_trading_days != null && `第 ${ex.lead_trading_days} 天突破 · `}
                等待回撤 {percent(ex.waiting_max_adverse_excursion_pct)}{ex.event_date && ` · 結果日 ${ex.event_date}`}</p>
              <dl className="flex flex-wrap gap-x-4 gap-y-1 border-t border-border-subtle pt-2">
                {([["次日開盤超額報酬", ex.next_open_excess_return_pct], ["次日開盤價格報酬", ex.next_open_return_pct]] as const)
                  .map(([label, value]) => <div key={label} className="flex gap-1">
                    <dt className="text-text-muted">{label}</dt>
                    <dd className="font-semibold tabular-nums">{percent(adjustCostReturn(value, exampleCost))}</dd>
                  </div>)}
              </dl>
            </li>
          ))}
        </ul>
        {filtered.length > 8 && <button type="button" aria-expanded={expanded} className="ui-button-secondary mt-3"
          onClick={() => setExpanded(!expanded)}>{expanded ? "收合實例" : `展開全部 ${filtered.length} 筆實例`}</button>}
      </>}
    </section>
  );
}
