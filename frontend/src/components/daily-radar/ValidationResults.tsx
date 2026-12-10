import { useRef, useState } from "react";
import type { DailyRadarValidationResponse } from "../../lib/dailyRadarTypes";
import { PoolQuality, poolDataGaps, poolGroups } from "./PoolQuality";
import { ResearchPoolQuality } from "./ResearchPoolQuality";
import { ValidationAudit } from "./ValidationAudit";
import { ValidationDiagnostics } from "./ValidationDiagnostics";
import { Verdict, WindowOverview } from "./ValidationOverview";
import { calendarIssue, hasGaps, panel, selectClass } from "./ValidationHelpers";

function Choice({ active, children, onClick }: { active: boolean; children: string; onClick: () => void }) {
  return (
    <button
      type="button"
      aria-pressed={active}
      onClick={onClick}
      className={`min-h-10 rounded-[8px] px-3 text-sm font-medium transition-colors duration-150 ${
        active ? "bg-accent text-accent-contrast" : "text-text-muted hover:bg-card-hover hover:text-text-primary"
      }`}
    >
      {children}
    </button>
  );
}

export function ValidationResults({
  data,
  loading,
  error,
  onRetry,
  lookbackDays,
  onLookbackChange,
}: {
  data: DailyRadarValidationResponse | undefined;
  loading: boolean;
  error: unknown;
  onRetry: () => void;
  lookbackDays: number;
  onLookbackChange: (days: number) => void;
}) {
  const [windowDays, setWindowDays] = useState(5);
  const [priority, setPriority] = useState<3 | 5>(3);
  const auditRef = useRef<HTMLDetailsElement>(null);
  const [tab, setTab] = useState<"rhythm" | "risk">("rhythm");
  const [cost, setCost] = useState("0");
  const [cohortId, setCohortId] = useState<string | null>(null);
  const [returnBasis, setReturnBasis] = useState("next_open");
  const cohort =
    data?.cohorts.find((c) => c.id === (cohortId ?? data.default_cohort_id)) ??
    data?.cohorts.find((c) => c.id === data.default_cohort_id) ??
    data?.cohorts[0];
  const groups = cohort?.windows[String(windowDays)];
  const focused = groups?.[`top_${priority}`];
  const rhythmGap = hasGaps(focused);
  function openAudit() {
    const audit = auditRef.current;
    if (!audit) return;
    audit.open = true;
    audit.querySelector("summary")?.focus({ preventScroll: true });
    audit.scrollIntoView({ block: "start" });
  }
  const poolComparison = cohort?.pool_comparison?.[String(windowDays)];
  const researchComparison = cohort?.research_pool_comparison?.[String(windowDays)];
  const returnGap = [poolComparison, ...Object.values(researchComparison?.cost_scenarios ?? {})].some(
    (comparison) => comparison && poolGroups.some(([key]) => poolDataGaps(comparison[key]) > 0),
  );
  const calendarGap = data && calendarIssue(data);
  const hasIssue = rhythmGap || returnGap || Boolean(calendarGap);
  const activeBasis = cohort?.research_pool_comparison ? returnBasis : "signal_close";

  return (
    <div className="space-y-5">
      {Boolean(error) && (
        <div role="alert" className={`${panel} space-y-2`}>
          <h2 className="font-semibold text-text-primary">驗證結果暫時無法載入</h2>
          <p className="text-sm text-text-muted">讀取失敗，請稍後重試。</p>
          {data && <p className="text-sm text-text-muted">更新失敗，以下保留上次成功讀取的驗證結果。</p>}
          <button type="button" onClick={onRetry} className="ui-button-secondary">
            重新讀取驗證結果
          </button>
        </div>
      )}
      {loading && !data && (
        <section className={panel} role="status">
          <p className="font-semibold text-text-primary">正在讀取驗證結果…</p>
          <p className="mt-2 text-sm text-text-muted">讀取已保存的統計，完成後會顯示樣本期間與資料完整度。</p>
        </section>
      )}
      {data && (
        <>
          <h2 className="text-lg font-semibold text-text-primary">突破前觀察驗證</h2>
          {hasIssue && (
            <div
              role="alert"
              className="flex flex-wrap items-center justify-between gap-3 rounded-lg border border-negative/50 bg-negative/5 p-3"
            >
              <p className="text-sm font-medium text-text-primary">
                {rhythmGap && `突破節奏診斷：每日前 ${priority} 檔的 ${windowDays} 日觀察有資料缺口。`}
                {returnGap && `報酬與風險體檢：${windowDays} 日報酬樣本有資料缺口。`}
                {calendarGap && "交易日曆證據不足以涵蓋查詢日。"}
              </p>
              <button type="button" onClick={openAudit} className="ui-button-secondary">
                展開資料健康與稽核明細
              </button>
            </div>
          )}
          {cohort && (
            <Verdict data={data} cohort={cohort} priority={priority} windowDays={windowDays} hasIssue={hasIssue} openAudit={openAudit} />
          )}
          <section className="flex flex-wrap items-start gap-x-5 gap-y-3" aria-label="驗證條件">
            {cohort && (
              <fieldset>
                <legend className="text-xs font-medium text-text-muted">優先候選範圍</legend>
                <div className="mt-1 inline-flex rounded-lg border border-border bg-surface-raised">
                  {([3, 5] as const).map((n) => (
                    <Choice key={n} active={priority === n} onClick={() => setPriority(n)}>{`每日前 ${n} 檔`}</Choice>
                  ))}
                </div>
              </fieldset>
            )}
            <label className="text-xs font-medium text-text-muted">
              驗證樣本期間
              <select
                className={selectClass}
                value={lookbackDays}
                onChange={(e) => onLookbackChange(Number(e.target.value))}
              >
                {[90, 180, 365, 1095].map((days) => (
                  <option key={days} value={days}>
                    最近 {days} 日
                  </option>
                ))}
              </select>
            </label>
            {cohort && (
              <details className="min-w-0 max-w-full self-end sm:ml-auto">
                <summary className="cursor-pointer py-2 text-sm font-medium text-text-secondary">進階口徑</summary>
                <label className="block text-xs text-text-muted">
                  策略批次
                  <select className={selectClass} value={cohort.id} onChange={(e) => setCohortId(e.target.value)}>
                    {data.cohorts.map((c, index) => (
                      <option key={c.id} value={c.id}>
                        {c.id === data.default_cohort_id ? "最新策略" : `歷史策略 ${index + 1}`} · {c.signal_start_date}{" "}
                        ～ {c.signal_end_date}
                      </option>
                    ))}
                  </select>
                </label>
              </details>
            )}
          </section>
          {!cohort ? (
            <section className={panel}>
              <h3 className="font-semibold text-text-primary">目前沒有可統計的觀察批次</h3>
              <p className="mt-2 text-sm text-text-muted">樣本期間內尚無公開入選紀錄。</p>
            </section>
          ) : (
            <>
              <WindowOverview cohort={cohort} priority={priority} windowDays={windowDays} onChange={setWindowDays} />
              <div role="tablist" aria-label="驗證結果詳情" className="flex border-b border-border">
                {(["rhythm", "risk"] as const).map((id) => (
                  <button
                    key={id}
                    role="tab"
                    type="button"
                    id={`validation-tab-${id}`}
                    aria-selected={tab === id}
                    tabIndex={tab === id ? 0 : -1}
                    aria-controls={`validation-panel-${id}`}
                    onClick={() => setTab(id)}
                    onKeyDown={(e) => {
                      if (!["ArrowLeft", "ArrowRight", "Home", "End"].includes(e.key)) return;
                      e.preventDefault();
                      const next =
                        e.key === "Home" ? "rhythm" : e.key === "End" ? "risk" : id === "rhythm" ? "risk" : "rhythm";
                      setTab(next);
                      document.getElementById(`validation-tab-${next}`)?.focus();
                    }}
                    className={`min-h-10 border-b-2 px-3 py-2 text-sm font-medium ${id === tab ? "border-accent text-accent" : "border-transparent text-text-muted"}`}
                  >
                    {id === "rhythm" ? "突破節奏診斷" : "報酬與風險體檢"}
                  </button>
                ))}
              </div>
              <section
                id="validation-panel-rhythm"
                role="tabpanel"
                aria-labelledby="validation-tab-rhythm"
                hidden={tab !== "rhythm"}
                className="space-y-4"
              >
                {tab === "rhythm" && (
                  <ValidationDiagnostics groups={groups} windowDays={windowDays} priority={priority} />
                )}
              </section>
              <section
                id="validation-panel-risk"
                role="tabpanel"
                aria-labelledby="validation-tab-risk"
                hidden={tab !== "risk"}
                className="space-y-4"
              >
                {tab === "risk" && (
                  <>
                    {cohort.research_pool_comparison && (
                      <label className="block text-xs font-medium text-text-muted">
                        報酬計算口徑
                        <select
                          value={activeBasis}
                          onChange={(e) => setReturnBasis(e.target.value)}
                          className={selectClass}
                        >
                          <option value="next_open">次日開盤起算（價格報酬）</option>
                          <option value="signal_close">訊號日收盤起算（歷史口徑）</option>
                        </select>
                      </label>
                    )}
                    {activeBasis === "next_open" ? (
                      researchComparison ? (
                        <ResearchPoolQuality
                          comparison={researchComparison}
                          windowDays={windowDays}
                          cost={cost}
                          onCostChange={setCost}
                        />
                      ) : (
                        <p className={panel}>此期間尚無次日開盤研究資料。</p>
                      )
                    ) : poolComparison ? (
                      <PoolQuality comparison={poolComparison} windowDays={windowDays} />
                    ) : (
                      <p className={panel}>此期間尚無訊號日收盤驗證資料。</p>
                    )}
                  </>
                )}
              </section>
            </>
          )}
          <ValidationAudit
            data={data}
            cohort={cohort}
            priority={priority}
            windowDays={windowDays}
            cost={cost}
            auditRef={auditRef}
          />
        </>
      )}
    </div>
  );
}
