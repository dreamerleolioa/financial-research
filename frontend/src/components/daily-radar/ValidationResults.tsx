import { useRef, useState } from "react";
import type { DailyRadarValidationResponse } from "../../lib/dailyRadarTypes";
import { MonthlyCalibrationCard } from "./MonthlyCalibrationCard";
import { PoolQuality } from "./PoolQuality";
import { NextOpenComparison, ResearchPoolQuality } from "./ResearchPoolQuality";
import { ValidationAudit } from "./ValidationAudit";
import { ValidationDiagnostics } from "./ValidationDiagnostics";
import { HorizonEvolution, VerdictCards } from "./ValidationOverview";
import { ValidationRecentExamples } from "./ValidationRecentExamples";
import {
  calendarIssue, coveragePercent, cutoffLabel, hasGaps, isPartial, observationCoverage, panel, poolDataGaps,
  poolGroups, publishable, selectClass, unavailable,
} from "./ValidationHelpers";
import { horizons, nextOpenModes, scopes, type NextOpenMode, type ReturnBasis, type ValidationScope } from "./ValidationNarrative";

function Choice({ active, label, onClick }: { active: boolean; label: string; onClick: () => void }) {
  return (
    <button type="button" aria-pressed={active} aria-label={label} onClick={onClick}
      className={`min-h-10 rounded-lg px-3 text-sm font-medium ${active ? "bg-accent text-accent-contrast" : "text-text-secondary hover:bg-card-hover"}`}>
      {label}
    </button>
  );
}

export function ValidationResults({ data, loading, error, onRetry, lookbackDays, onLookbackChange }: {
  data: DailyRadarValidationResponse | undefined; loading: boolean; error: unknown; onRetry: () => void;
  lookbackDays: number; onLookbackChange: (days: number) => void;
}) {
  const [windowDays, setWindowDays] = useState(10);
  const [scope, setScope] = useState<ValidationScope>("top_3");
  const [tab, setTab] = useState<"rhythm" | "risk">("rhythm");
  const [cost, setCost] = useState("0");
  const [returnBasis, setReturnBasis] = useState<ReturnBasis>("next_open");
  const [mode, setMode] = useState<NextOpenMode>("cost_scenarios");
  const [cohortId, setCohortId] = useState<string | null>(null);
  const auditRef = useRef<HTMLDetailsElement>(null);
  const cohort = data?.cohorts.find(c => c.id === cohortId) ??
    data?.cohorts.find(c => c.id === data.default_cohort_id) ?? data?.cohorts[0];
  const hasResearch = Object.keys(cohort?.research_pool_comparison ?? {}).length > 0;
  const activeBasis = hasResearch ? returnBasis : "signal_close";
  const selection = { windowDays, scope, activeBasis, cost };
  const groups = cohort?.windows[windowDays];
  const focused = groups?.[scope];
  const historical = cohort?.pool_comparison?.[windowDays];
  const research = cohort?.research_pool_comparison?.[windowDays];
  const rhythmGap = hasGaps(focused);
  const historicalGap = historical && poolGroups.some(([key]) => poolDataGaps(historical[key]) > 0);
  const activeMode = activeBasis === "next_open" ? mode : "cost_scenarios";
  const researchGap = Object.values(research?.[activeMode] ?? {}).some(report =>
    poolGroups.some(([key]) => poolDataGaps(report[key]) > 0 || report[key].missing_risk_count > 0));
  const calendarGap = data && calendarIssue(data);
  const hasIssue = Boolean(rhythmGap || historicalGap || researchGap || calendarGap);
  const readable = publishable(focused);
  const status = hasIssue ? "有資料缺口" : readable ? "可判讀" : unavailable(focused) === "樣本累積中" ? "樣本累積中" : "資料不足";
  function openAudit() {
    const audit = auditRef.current;
    if (!audit) return;
    audit.open = true;
    audit.querySelector("summary")?.focus({ preventScroll: true });
    audit.scrollIntoView({ block: "start" });
  }

  return (
    <div className="min-w-0 space-y-4">
      <header>
        <h2 className="text-xl font-semibold text-text-primary">雷達歷史成績單</h2>
        <p className="mt-1 text-sm leading-relaxed text-text-muted">回顧過去入選股票後續是否走出突破、跑贏大盤，用來判斷觀察名單的參考價值與追蹤節奏。（歷史統計僅供參考，不構成買賣建議）</p>
      </header>
      {Boolean(error) && <div role="alert" className={`${panel} space-y-2`}>
        <h3 className="font-semibold text-text-primary">驗證結果暫時無法載入</h3>
        <p className="text-sm text-text-muted">讀取失敗，請稍後重試。</p>
        {data && <p className="text-sm text-text-muted">更新失敗，以下保留上次成功讀取的驗證結果。</p>}
        <button type="button" onClick={onRetry} className="ui-button-secondary">重新讀取驗證結果</button>
      </div>}
      {loading && !data && <section className={panel} role="status">
        <p className="font-semibold text-text-primary">正在讀取驗證結果…</p>
        <p className="mt-2 text-sm text-text-muted">讀取已保存的統計，完成後會顯示樣本期間與資料完整度。</p>
      </section>}
      {data && <>
        <section aria-label="驗證條件" className={`${panel} flex flex-wrap items-start gap-x-5 gap-y-3`}>
          <fieldset className="min-w-0">
            <legend className="text-xs font-medium text-text-muted">追蹤天期</legend>
            <div className="mt-1 flex flex-wrap rounded-lg border border-border bg-surface">
              {horizons.map(day => <Choice key={day} label={`${day} 日`} active={windowDays === day} onClick={() => setWindowDays(day)} />)}
            </div>
          </fieldset>
          <fieldset className="min-w-0">
            <legend className="text-xs font-medium text-text-muted">關注範圍</legend>
            <div className="mt-1 flex flex-wrap rounded-lg border border-border bg-surface">
              {(["top_3", "top_5", "all_selected"] as const).map(key =>
                <Choice key={key} label={scopes[key].label} active={scope === key} onClick={() => setScope(key)} />)}
            </div>
          </fieldset>
          <label className="text-xs font-medium text-text-muted">
            驗證樣本期間
            <select className={selectClass} value={lookbackDays} onChange={e => onLookbackChange(Number(e.target.value))}>
              {[90, 180, 365, 1095].map(days => <option key={days} value={days}>最近 {days} 日</option>)}
            </select>
          </label>
          {cohort && <details className="min-w-0 max-w-full basis-full border-t border-border-subtle pt-1">
            <summary className="w-fit cursor-pointer py-2 text-sm font-medium text-text-secondary">進階口徑</summary>
            <div className="flex flex-wrap gap-3 pb-1 text-xs text-text-muted">
              <label className="min-w-0 max-w-full">策略批次
                <select className={selectClass} value={cohort.id} onChange={e => setCohortId(e.target.value)}>
                  {data.cohorts.map((c, index) => <option key={c.id} value={c.id}>
                    {c.id === data.default_cohort_id ? "最新策略" : `歷史策略 ${index + 1}`} · {c.signal_start_date} ～ {c.signal_end_date}
                  </option>)}
                </select>
              </label>
              {hasResearch && <label>報酬計算口徑
                <select className={selectClass} value={activeBasis} onChange={e => setReturnBasis(e.target.value === "next_open" ? "next_open" : "signal_close")}>
                  <option value="next_open">次日開盤起算</option>
                  <option value="signal_close">訊號日收盤起算（歷史口徑）</option>
                </select>
              </label>}
              {activeBasis === "next_open" && <label>假設總成本
                <select className={selectClass} value={cost} onChange={e => setCost(e.target.value)}>
                  {["0", "0.5", "1"].map(value => <option key={value} value={value}>{value}%</option>)}
                </select>
              </label>}
            </div>
          </details>}
        </section>
        <section role={hasIssue ? "alert" : "status"} aria-label="資料健康狀態"
          className={`flex flex-wrap items-center gap-x-3 gap-y-1 rounded-lg border px-3 py-2 text-xs text-text-secondary ${hasIssue ? "border-negative/50 bg-negative/5" : "border-border bg-surface"}`}>
          <strong className="inline-flex items-center gap-2 text-sm text-text-primary">
            <span aria-hidden="true" className={`size-2 shrink-0 rounded-full ${hasIssue ? "bg-negative" : readable ? "bg-positive" : "bg-signal"}`} />
            {status}
          </strong>
          {focused && <span>{scopes[scope].short} · 覆蓋狀態 {observationCoverage(focused)}
            {!isPartial(focused) && focused.coverage_ratio != null && `（${coveragePercent(focused.evaluated_observation_count, focused)}）`}</span>}
          {!calendarGap && !!focused?.immature_observation_count && <span>未滿期 {focused.immature_observation_count} 筆，正常等待滿期，非異常</span>}
          {rhythmGap && <span>技術結構追蹤：{scopes[scope].short}的 {windowDays} 日觀察有資料缺口。</span>}
          {(historicalGap || researchGap) && <span>模擬報酬與風險：{[researchGap && "次日開盤", historicalGap && "訊號日收盤"].filter(Boolean).join("、")}的 {windowDays} 日對照有資料缺口。</span>}
          {calendarGap && <span>交易日曆證據不足以涵蓋查詢日。</span>}
          <span>{cutoffLabel(data)}</span>
          <button type="button" onClick={openAudit} className="ui-button-secondary ml-auto">{hasIssue ? "展開資料健康與稽核明細" : "查看稽核明細"}</button>
        </section>
        {!cohort ? <section className={panel}>
          <h3 className="font-semibold text-text-primary">目前沒有可統計的觀察批次</h3>
          <p className="mt-2 text-sm text-text-muted">樣本期間內尚無公開入選紀錄。</p>
        </section> : <>
          <VerdictCards cohort={cohort} calendarGap={Boolean(calendarGap)} effectiveDate={data.effective_as_of_date ?? null} {...selection} />
          <HorizonEvolution cohort={cohort} {...selection} onChange={setWindowDays} />
          <ValidationRecentExamples key={`${cohort.id}:${data.lookback_days}:${windowDays}:${scope}`}
            examples={cohort.recent_examples?.[windowDays]} immatureCount={focused?.immature_observation_count}
            calendarGap={Boolean(calendarGap)} {...selection} />
          <div role="tablist" aria-label="驗證結果詳情" className="flex border-b border-border">
            {(["rhythm", "risk"] as const).map(id => (
              <button key={id} role="tab" type="button" id={`validation-tab-${id}`}
                aria-selected={tab === id} tabIndex={tab === id ? 0 : -1} aria-controls={`validation-panel-${id}`}
                onClick={() => setTab(id)} onKeyDown={e => {
                  if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
                  e.preventDefault();
                  const next = e.key === "Home" ? "rhythm" : e.key === "End" ? "risk" : id === "rhythm" ? "risk" : "rhythm";
                  setTab(next);
                  document.getElementById(`validation-tab-${next}`)?.focus();
                }}
                className={`min-h-10 border-b-2 px-3 py-2 text-sm font-medium ${id === tab ? "border-accent text-accent" : "border-transparent text-text-muted"}`}>
                {id === "rhythm" ? "技術結構追蹤" : "模擬報酬與風險"}
              </button>
            ))}
          </div>
          <section id="validation-panel-rhythm" role="tabpanel" aria-labelledby="validation-tab-rhythm" hidden={tab !== "rhythm"} className="space-y-3">
            {tab === "rhythm" && <ValidationDiagnostics groups={groups} windowDays={windowDays} scope={scope} />}
          </section>
          <section id="validation-panel-risk" role="tabpanel" aria-labelledby="validation-tab-risk" hidden={tab !== "risk"}>
            {tab === "risk" && (activeBasis === "next_open"
              ? research ? <div className="min-w-0 space-y-3 pt-3">
                <div role="group" aria-label="次日開盤報酬口徑" data-testid="next-open-mode-tabs"
                  className="flex flex-wrap gap-1 rounded-xl border border-border bg-surface p-1">
                  {nextOpenModes.map(([key, label]) =>
                    <Choice key={key} active={key === mode} label={label} onClick={() => setMode(key)} />)}
                </div>
                <NextOpenComparison comparison={research} scope={scope} cost={cost} mode={mode} />
                <ResearchPoolQuality comparison={research} windowDays={windowDays} scope={scope} cost={cost} mode={mode} />
              </div> : <p className={panel}>此期間尚無次日開盤研究資料。</p>
              : historical ? <PoolQuality comparison={historical} windowDays={windowDays} scope={scope} /> : <p className={panel}>此期間尚無訊號日收盤驗證資料。</p>)}
          </section>
        </>}
        <ValidationAudit data={data} cohort={cohort} windowDays={windowDays} scope={scope} cost={cost} mode={activeMode} auditRef={auditRef} />
      </>}
      <MonthlyCalibrationCard />
    </div>
  );
}
