import type {
  DailyRadarObservationStats as Stats,
  DailyRadarValidationCohort,
  DailyRadarValidationResponse,
} from "../../lib/dailyRadarTypes";
import {
  calendarIssue,
  cutoffLabel,
  difference,
  lead,
  observationCoverage,
  panel,
  percent,
  isPartial,
  meetsPartialThreshold,
  publishable,
  rate,
  unavailable,
} from "./ValidationHelpers";

function Rhythm({ stats, risk = false }: { stats?: Stats; risk?: boolean }) {
  if (!stats || !publishable(stats))
    return (
      <span className="mt-2 block text-sm text-text-muted">
        {unavailable(stats)}
        {stats?.coverage_ratio != null && ` · 覆蓋率 ${percent(stats.coverage_ratio, 100)}`}
      </span>
    );
  return (
    <span className="mt-2 block space-y-1 text-xs leading-relaxed text-text-muted">
      <span className="block font-medium text-text-primary">
        突破 {rate(stats, "confirmation_rate")} ／ 失效 {rate(stats, "invalidation_rate")}
      </span>
      <span className="block">
        平均等 {lead(stats)}
        {risk && ` · 平均等待最大不利波動 ${percent(stats.mean_waiting_max_adverse_excursion_pct)}`}
      </span>
      {isPartial(stats) && <span className="block">{observationCoverage(stats)}</span>}
    </span>
  );
}

type Selection = { cohort: DailyRadarValidationCohort; priority: number; windowDays: number };

export function Verdict({
  data,
  cohort,
  priority,
  windowDays,
  hasIssue,
  openAudit,
}: Selection & {
  data: DailyRadarValidationResponse;
  hasIssue: boolean;
  openAudit: () => void;
}) {
  const groups = cohort.windows[windowDays];
  const focused = groups?.[`top_${priority}`];
  const remaining = groups?.[`remaining_after_${priority}`];
  const readable = focused && publishable(focused) && (!isPartial(focused) || meetsPartialThreshold(focused));
  const status = hasIssue ? "有資料缺口" : readable ? "可判讀" : unavailable(focused);
  const firstCount = focused && focused.selected_count - focused.excluded_repeat_count;
  const immature = focused?.immature_observation_count;
  return (
    <section aria-label="策略體檢結論" className="grid gap-3 lg:grid-cols-[1fr_1.45fr_1fr]">
      <div className={panel}>
        <h3 className="text-sm text-text-muted">資料可信度 · {windowDays} 日</h3>
        <p className="mt-2 flex items-center gap-2 text-lg font-semibold">
          <span
            aria-hidden="true"
            className={`size-2.5 rounded-full ${hasIssue ? "bg-negative" : readable ? "bg-positive" : "bg-signal"}`}
          />
          {status}
        </p>
        {focused && (
          <p className="mt-2 text-xs text-text-muted">
            每日前 {priority} 檔 · {observationCoverage(focused)}
          </p>
        )}
        {!calendarIssue(data) && firstCount != null && firstCount > 0 && immature != null && (
          <p className="mt-1 text-xs text-text-muted">
            首次觀察中，已滿期 {firstCount - immature} 筆（{percent((firstCount - immature) / firstCount, 100)}
            ），未滿期 {immature} 筆（{percent(immature / firstCount, 100)}）。
          </p>
        )}
        {!hasIssue && status === "樣本累積中" && !!immature && <p className="mt-1 text-xs">正常等待滿期，非異常</p>}
        <p className="mt-2 text-xs text-text-muted">{cutoffLabel(data)}</p>
        {hasIssue && (
          <button className="mt-2 text-sm text-accent underline" onClick={openAudit}>
            查看稽核明細
          </button>
        )}
      </div>
      <div className={panel}>
        <h3 className="text-sm text-text-muted">短／中波段突破節奏 · 每日前 {priority} 檔</h3>
        <div className="mt-3 grid grid-cols-2 divide-x divide-border">
          {[10, 40].map((day) => (
            <div key={day} className="pr-2 last:pl-3">
              <h4 className="text-sm font-semibold">
                {day === 10 ? "短波段" : "中波段"}（{day} 日）
              </h4>
              <Rhythm stats={cohort.windows[day]?.[`top_${priority}`]} />
            </div>
          ))}
        </div>
      </div>
      <div className={panel}>
        <h3 className="text-sm text-text-muted">排序有效度 · {windowDays} 日</h3>
        <p className="my-2 text-sm font-semibold">每日前 {priority} 檔 − 其餘候選</p>
        {(
          [
            ["突破確認率差", "confirmation_rate"],
            ["突破前失效率差", "invalidation_rate"],
          ] as const
        ).map(([label, key]) => (
          <p key={key} className="flex flex-wrap justify-between gap-x-2 text-sm">
            {label}
            <strong className="tabular-nums">{difference(focused, remaining, key)}</strong>
          </p>
        ))}
        <p className="mt-2 text-xs text-text-muted">pp 表示兩組相差的百分點。</p>
      </div>
    </section>
  );
}

export function WindowOverview({
  cohort,
  priority,
  windowDays,
  onChange,
}: Selection & { onChange: (days: number) => void }) {
  return (
    <section className={panel} aria-label="短／中波段全週期總覽">
      <h3 className="font-semibold">全週期總覽 · 每日前 {priority} 檔</h3>
      <div className="mt-3 grid gap-4 lg:grid-cols-[2fr_3fr]">
        {[
          [5, 10],
          [20, 40, 60],
        ].map((days) => (
          <div key={days[0]}>
            <h4 className="mb-2 text-xs font-semibold text-text-muted">{days.length === 2 ? "短波段" : "中波段"}</h4>
            <div className={`grid grid-cols-2 gap-2 ${days.length === 3 ? "sm:grid-cols-3" : ""}`}>
              {days.map((day) => (
                <button
                  key={day}
                  type="button"
                  aria-label={`${day} 日`}
                  aria-pressed={day === windowDays}
                  aria-describedby={`rhythm-${day}`}
                  onClick={() => onChange(day)}
                  className={`rounded-lg border p-3 text-left ${day === windowDays ? "border-accent bg-accent-soft" : "border-border hover:bg-card-hover"}`}
                >
                  <span className="font-semibold">{day} 日</span>
                  <span id={`rhythm-${day}`} className="block">
                    <Rhythm stats={cohort.windows[day]?.[`top_${priority}`]} risk />
                  </span>
                </button>
              ))}
            </div>
          </div>
        ))}
      </div>
    </section>
  );
}
