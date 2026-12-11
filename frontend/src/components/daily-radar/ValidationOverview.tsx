import type { ReactNode } from "react";
import type { DailyRadarValidationCohort } from "../../lib/dailyRadarTypes";
import { isPartial, lead, meansAvailable, observationCoverage, panel, percent, publishable, rate, unavailable } from "./ValidationHelpers";
import {
  breakoutNarrative, confidenceSummary, distribution, horizons, rankingVerdict, returnNarrative, scopes,
  selectedVerdict, waitingNarrative, type ReturnBasis, type ValidationScope,
} from "./ValidationNarrative";

type Selection = { cohort: DailyRadarValidationCohort; scope: ValidationScope; windowDays: number; activeBasis: ReturnBasis; cost: string };

export function DistributionBar({ segments, detailed = false }: {
  segments: NonNullable<ReturnType<typeof distribution>>; detailed?: boolean;
}) {
  return (
    <span role="img"
      aria-label={`滿期結果分佈：${segments.map(s => `${s.label} ${percent(s.fraction, 100)}`).join("、")}`}
      className={`flex w-full overflow-hidden rounded-full ${detailed ? "h-3" : "h-1.5"}`}>
      {segments.map(s => <span key={s.label} className={s.color} style={{ width: `${s.fraction * 100}%` }} />)}
    </span>
  );
}

function Question({ title, basis, children }: { title: string; basis: string; children: ReactNode }) {
  return (
    <article aria-label={title} className={`${panel} space-y-3`}>
      <header className="flex flex-wrap items-start justify-between gap-2">
        <h3 className="text-sm font-semibold text-text-primary">{title}</h3>
        <span className="ui-badge">{basis}</span>
      </header>
      {children}
    </article>
  );
}

const headline = "text-2xl font-semibold tabular-nums text-text-primary";
const explanation = "text-sm leading-relaxed text-text-secondary";

export function VerdictCards({ cohort, scope, windowDays, activeBasis, cost, calendarGap, effectiveDate }: Selection & {
  calendarGap: boolean; effectiveDate: string | null;
}) {
  const groups = cohort.windows[windowDays];
  const focused = groups?.[scope];
  const segments = distribution(focused);
  const returns = returnNarrative(cohort, windowDays, scope, activeBasis, cost);
  const ranking = scope !== "all_selected" ? rankingVerdict(groups, scope) : null;
  const selected = selectedVerdict(returns.comparison);

  return (
    <section aria-label="策略體檢結論" className="grid gap-3 md:grid-cols-2">
      <Question title="首次入選後，有多少檔突破？" basis="首次入選去重">
        <p className={headline} data-testid="confirmation-rate">{rate(focused, "confirmation_rate")}</p>
        <p className={explanation}>{breakoutNarrative(focused, windowDays, { calendarGap, effectiveDate })}</p>
        {segments && <div className="space-y-1.5">
          <DistributionBar segments={segments} />
          <p className="text-xs text-text-muted">
            {segments.map(s => `${s.label} ${percent(s.fraction, 100)}`).join(" · ")}
          </p>
        </div>}
      </Question>
      <Question title="通常等幾天，期間會回撤多少？" basis="首次入選去重">
        <p className={headline}>{focused && meansAvailable(focused) ? lead(focused) : unavailable(focused)}</p>
        <p className={explanation}>{waitingNarrative(focused, { calendarGap, effectiveDate })}</p>
      </Question>
      <Question title="有多少訊號跑贏大盤，下檔風險多大？" basis="每日全部訊號">
        <p className={headline}><span className="mr-2 text-sm font-medium text-text-muted">勝大盤比例</span>{returns.winRate}</p>
        <dl className="grid grid-cols-2 gap-2 border-y border-border-subtle py-2 text-xs sm:grid-cols-3">
          {[["超額報酬中位數", returns.excess], ["中位回撤", returns.drawdown, returns.riskPartial], ["最差 10% 平均", returns.tail]].map(([label, value, note]) =>
            <div key={label}>
              <dt className="text-text-muted">{label}</dt>
              <dd className="mt-1 font-semibold tabular-nums">
                <span>{value}</span>
                {note && <small className="block font-normal text-text-muted">{note}</small>}
              </dd>
            </div>)}
        </dl>
        <p className={explanation}>{returns.summary}</p>
        <p className="text-xs text-text-muted">{scopes[scope].short} · {returns.basisNote}</p>
      </Question>
      <Question title={ranking ? "排名靠前的候選更有優勢嗎？" : "全部入池比未入選對照組表現好嗎？"} basis={ranking ? "首次入選去重" : "每日全部訊號"}>
        <p className="w-fit rounded-lg bg-accent-soft px-3 py-1.5 text-lg font-semibold text-text-primary">{ranking ? ranking.badge : selected.badge}</p>
        {ranking ? <>
          <p className="text-sm text-text-secondary">{scopes[scope].short}與其餘候選的差距（pp 為百分點）</p>
          <p className="flex flex-wrap gap-x-4 gap-y-1 text-sm font-semibold tabular-nums">
            <span className={ranking.breakout.tone}>{ranking.breakout.text}</span>
            <span className={ranking.invalidation.tone}>{ranking.invalidation.text}</span>
          </p>
          {ranking.coverage && <p className="text-xs text-text-muted">{ranking.coverage}</p>}
        </> : <>
          <p className={explanation}>{selected.medians}</p>
          <p className="text-xs text-text-muted">{returns.basisNote}{selected.coverage && ` · ${selected.coverage}`}</p>
        </>}
        <p className="border-t border-border-subtle pt-2 text-xs leading-relaxed text-text-muted">
          每日全部訊號 · 入池與未入選對照組 · {confidenceSummary(returns.confidence)}
        </p>
      </Question>
    </section>
  );
}

export function HorizonEvolution({ cohort, scope, windowDays, activeBasis, cost, onChange }: Selection & { onChange: (day: number) => void }) {
  return (
    <section aria-label="各天期演變一覽" className={panel}>
      <h3 className="font-semibold">各天期演變一覽 · {scopes[scope].short}</h3>
      <div className="mt-3 space-y-1">
        {horizons.map(day => {
          const stats = cohort.windows[day]?.[scope];
          const segments = distribution(stats);
          const returns = returnNarrative(cohort, day, scope, activeBasis, cost);
          return (
            <button type="button" key={day} aria-label={`檢視 ${day} 日明細`} aria-pressed={windowDays === day}
              aria-describedby={`validation-horizon-${day}`} onClick={() => onChange(day)}
              className={`block w-full rounded-lg border p-3 text-left ${day === windowDays ? "border-accent bg-accent-soft" : "border-border-subtle bg-surface hover:bg-card-hover"}`}>
              <span id={`validation-horizon-${day}`} className="grid grid-cols-2 items-start gap-2 text-xs md:grid-cols-[0.85fr_1.4fr_1fr_1fr_1fr]">
                <span><strong className="block text-sm">{day} 日</strong><span className="text-text-muted">{day <= 10 ? "短波段" : "中波段"}</span></span>
                <span className="space-y-1">
                  <span className="block">突破 {rate(stats, "confirmation_rate")} ／ 失效 {rate(stats, "invalidation_rate")}</span>
                  {segments && <DistributionBar segments={segments} />}
                  {stats && publishable(stats) && isPartial(stats) && <span className="block text-text-muted">{observationCoverage(stats)}</span>}
                </span>
                <span>平均等候 <strong className="block tabular-nums">{stats && meansAvailable(stats) ? lead(stats) : unavailable(stats)}</strong></span>
                <span>勝大盤比例 <strong className="block tabular-nums">{returns.winRate}</strong>{returns.partial}</span>
                <span>超額中位數 <strong className="block tabular-nums">{returns.excess}</strong></span>
              </span>
            </button>
          );
        })}
      </div>
    </section>
  );
}
