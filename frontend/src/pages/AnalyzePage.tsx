import { useEffect, useRef, useState, type ReactNode } from "react";
import { useSearchParams } from "react-router-dom";
import { analyzeSymbol } from "../lib/analyzeApi";
import type { AnalysisRedFlag, AnalyzeResponse, PositionRiskPlan } from "../lib/analysisTypes";
import { StockStructureChart } from "../components/charts/StockStructureChart";
import { TechnicalIndicatorsPanel } from "../components/TechnicalIndicatorsPanel";
import { WorkspaceEmptyState } from "../components/app-shell/WorkspaceEmptyState";
import { PinSentinelButton } from "../components/sentinel/PinSentinelButton";
import { formatAnalysisError } from "../lib/presentationLabels";
import { buildRedTeamPromptCopyText } from "../lib/redTeamPrompt";
import {
  buildLocalSignalFacts,
  buildTechnicalIndicatorsCopyText,
  COPY_STATUS_RESET_MS,
  getAnalyzeSymbolName,
  buildTechnicalIndicatorsNeutralPromptCopyText,
  writeClipboardText,
} from "../lib/technicalIndicators";

const copyOptions = {
  packet: { label: "客觀資料包", build: buildTechnicalIndicatorsCopyText },
  neutral: { label: "數據＋中立提問框", build: buildTechnicalIndicatorsNeutralPromptCopyText },
  redTeam: { label: "資料包＋反方挑刺 Prompt", build: buildRedTeamPromptCopyText },
};

function getPositionPlan(result: AnalyzeResponse | null): PositionRiskPlan | null {
  const action = result?.action_plan;
  const plan = result?.position_risk_plan ?? action?.position_risk_plan;
  if (plan) return plan;
  if (action && [
    action.entry_low, action.entry_high, action.stop_loss_price, action.chase_limit_price,
    action.risk_budget_pct, action.stop_distance_pct, action.max_position_pct, action.intraday_estimated_max_position_pct,
  ].some(value => value != null)) return action;
  return null;
}

function RiskBanner({ flags, veto }: { flags: AnalysisRedFlag[]; veto: boolean }) {
  if (!flags.length) return null;
  return (
    <section role="alert" className={`rounded-lg border-l-4 p-3 text-sm ${veto
      ? "border-red-600 bg-red-50 text-red-900 dark:bg-red-950 dark:text-red-200"
      : "border-amber-500 bg-amber-50 text-amber-950 dark:bg-amber-950 dark:text-amber-200"}`}>
      <h3 className="font-bold">{veto ? "排雷紅燈（一票否決・觀望 0%）" : "風險降級警示"}</h3>
      <ul className="mt-2 space-y-1">
        {flags.map(({ title, detail }, index) => (
          <li key={index} className="flex flex-wrap gap-x-2 [overflow-wrap:anywhere]">
            <strong>{title}</strong><span>{detail}</span>
          </li>
        ))}
      </ul>
    </section>
  );
}

function PositionRiskCards({ plan, veto, isFinal, targetZone, reference }: {
  plan: PositionRiskPlan;
  veto: boolean;
  isFinal: boolean;
  targetZone: string | null;
  reference: string | null;
}) {
  const zone = plan.entry_low != null && plan.entry_high != null
    ? `${plan.entry_low} – ${plan.entry_high}` : targetZone;
  const distance = plan.stop_distance_pct;
  const estimate = plan.intraday_estimated_max_position_pct;
  const cap = plan.max_position_pct;
  let position = cap != null ? `上限 ${cap}%` : plan.suggested_position_size;
  if (!isFinal) position = `盤中暫估 ${estimate == null ? "—" : `${estimate}%`}`;
  if (veto || (isFinal && cap === 0)) position = "觀望 0%";
  const cards = [
    { label: "觀察買區", value: zone, note: "留意回測時的量價變化" },
    { label: "跳空勿追上限（+3.5%）", value: plan.chase_limit_price,
      note: plan.chase_limit_price == null ? null : "隔日開盤高於此價勿追高" },
    { label: "硬性停損防守價", value: plan.stop_loss_price ?? reference,
      note: distance != null && plan.stop_loss_price != null ? `距現價 -${distance}%` : null },
    { label: `${plan.risk_budget_pct ?? 1}% 風險預算部位上限`, value: position,
      note: !isFinal ? "目前上限 0%，收盤確認前不建新倉" : veto ? "排雷條件未解除" : "單筆風險預算 ÷ 停損距離" },
  ];
  return (
    <section aria-label="部位與風控" className="grid min-w-0 gap-2 sm:grid-cols-2 xl:grid-cols-4">
      {cards.map(({ label, value, note }) => (
        <div key={label} className="min-w-0 rounded-lg border border-border-subtle bg-card-hover p-3">
          <h3 className="text-xs font-medium text-text-secondary">{label}</h3>
          <p className="mt-1 text-lg font-semibold tabular-nums text-text-primary [overflow-wrap:anywhere]">{value ?? "—"}</p>
          {note && <p className="mt-1 text-xs text-text-muted">{note}</p>}
        </div>
      ))}
    </section>
  );
}

const ACTION_TAG_MAP: Record<string, { emoji: string; label: string; color: string }> = {
  opportunity: { emoji: "🟢", label: "機會", color: "text-green-600" },
  overheated: { emoji: "🔴", label: "過熱", color: "text-red-600" },
  neutral: { emoji: "🔵", label: "中性", color: "text-blue-500" },
};

const SIGNAL_DIRECTION_BADGE: Record<string, { label: string; cls: string }> = {
  strong_bullish: { label: "強烈偏多", cls: "bg-emerald-100 text-emerald-800" },
  bullish: { label: "偏多", cls: "bg-green-100 text-green-800" },
  mixed: { label: "中性／混合", cls: "bg-badge-neutral-bg text-badge-neutral-text" },
  bearish: { label: "偏空", cls: "bg-orange-100 text-orange-800" },
  strong_bearish: { label: "強烈偏空", cls: "bg-red-100 text-red-800" },
};

function signalDirectionLevel(
  score: number | null,
): "strong_bullish" | "bullish" | "mixed" | "bearish" | "strong_bearish" | null {
  if (score == null) return null;
  if (score >= 80) return "strong_bullish";
  if (score >= 60) return "bullish";
  if (score > 40) return "mixed";
  if (score > 20) return "bearish";
  return "strong_bearish";
}

function TriggersSection({
  upgradeTriggers,
  downgradeTriggers,
}: {
  upgradeTriggers?: string[];
  downgradeTriggers?: string[];
}) {
  const [open, setOpen] = useState(false);
  const hasUpgrade = upgradeTriggers && upgradeTriggers.length > 0;
  const hasDowngrade = downgradeTriggers && downgradeTriggers.length > 0;

  if (!hasUpgrade && !hasDowngrade) return null;

  return (
    <div>
      <button
        onClick={() => setOpen((v) => !v)}
        className="flex items-center gap-1 text-xs text-text-muted hover:text-text-primary transition-colors"
      >
        <span>{open ? "▲" : "▼"}</span>
        條件變化
      </button>
      {open && (
        <div className="mt-2 space-y-2">
          {hasUpgrade && (
            <div>
              <p className="text-xs font-semibold text-emerald-600 mb-1">升級觸發</p>
              <ul className="space-y-0.5">
                {upgradeTriggers!.map((t, i) => (
                  <li key={i} className="text-xs text-text-primary flex gap-1.5">
                    <span className="text-emerald-500 shrink-0">↑</span>
                    {t}
                  </li>
                ))}
              </ul>
            </div>
          )}
          {hasDowngrade && (
            <div>
              <p className="text-xs font-semibold text-amber-600 mb-1">降級觸發</p>
              <ul className="space-y-0.5">
                {downgradeTriggers!.map((t, i) => (
                  <li key={i} className="text-xs text-text-primary flex gap-1.5">
                    <span className="text-amber-500 shrink-0">↓</span>
                    {t}
                  </li>
                ))}
              </ul>
            </div>
          )}
        </div>
      )}
    </div>
  );
}

export default function AnalyzePage() {
  const [searchParams] = useSearchParams();
  const querySymbol = searchParams.get("symbol") ?? "2330.TW";
  const [symbol, setSymbol] = useState(querySymbol);
  const symbolInputRef = useRef<HTMLInputElement>(null);
  const [loading, setLoading] = useState(false);
  const [result, setResult] = useState<AnalyzeResponse | null>(null);

  useEffect(() => {
    setSymbol(querySymbol);
  }, [querySymbol]);

  const abortControllerRef = useRef<AbortController | null>(null);

  const [technicalCopyStatus, setTechnicalCopyStatus] = useState("");
  const latestCopy = useRef(0);
  const technicalCopyResetTimerRef = useRef<number | null>(null);

  useEffect(() => {
    return () => {
      latestCopy.current += 1;
      if (technicalCopyResetTimerRef.current != null) {
        window.clearTimeout(technicalCopyResetTimerRef.current);
      }
    };
  }, []);

  function updateTechnicalCopyStatus(status: string) {
    if (technicalCopyResetTimerRef.current != null) {
      window.clearTimeout(technicalCopyResetTimerRef.current);
    }

    setTechnicalCopyStatus(status);

    if (status) {
      technicalCopyResetTimerRef.current = window.setTimeout(() => {
        setTechnicalCopyStatus("");
        technicalCopyResetTimerRef.current = null;
      }, COPY_STATUS_RESET_MS);
    }
  }

  async function handleCopyTechnicalIndicators(mode: keyof typeof copyOptions): Promise<void> {
    if (!result) return;

    const request = ++latestCopy.current;
    updateTechnicalCopyStatus("");
    const { label, build } = copyOptions[mode];
    try {
      await writeClipboardText(build(result, snapshot));
      if (request === latestCopy.current) updateTechnicalCopyStatus(`已複製${label}`);
    } catch {
      if (request === latestCopy.current) updateTechnicalCopyStatus(`${label}複製失敗`);
    }
  }

  async function handleAnalyze() {
    if (!symbol.trim()) return;
    latestCopy.current += 1;
    updateTechnicalCopyStatus("");

    // 取消上一個尚未完成的請求
    abortControllerRef.current?.abort();
    const controller = new AbortController();
    abortControllerRef.current = controller;

    setLoading(true);
    setResult(null);
    const normalizedSymbol = symbol.trim().toUpperCase();
    const unsupportedInstrument = !/^[1-9][0-9]{3}\.(TW|TWO)$/.test(normalizedSymbol);
    try {
      if (unsupportedInstrument) {
        throw new Error("目前僅支援台灣上市與上櫃個股，不支援 ETF、權證或特別股分析。");
      }
      const data = await analyzeSymbol({ symbol: normalizedSymbol }, controller.signal);
      setResult(data);
    } catch (err) {
      if (err instanceof Error && err.name === "AbortError") return; // 使用者已送出新請求，忽略
      setResult({
        snapshot: {},
        symbol_name: null,
        analysis: "",
        confidence_score: null,
        cross_validation_note: null,
        strategy_type: null,
        entry_zone: null,
        stop_loss: null,
        holding_period: null,
        action_plan_tag: null,
        action_plan: null,
        risk_state: null,
        risk_state_label: null,
        discipline_triggers: [],
        observation_conditions: [],
        risk_control_reference: null,
        command_language_deprecated: {},
        institutional_flow_label: null,
        data_confidence: null,
        is_final: true,
        intraday_disclaimer: null,
        errors: [{ code: unsupportedInstrument ? "UNSUPPORTED_INSTRUMENT" : "NETWORK_ERROR", message: unsupportedInstrument ? "目前僅支援台灣上市與上櫃個股，不支援 ETF、權證或特別股分析。" : "分析服務連線失敗" }],
      });
    } finally {
      setLoading(false);
    }
  }

  const confidenceScore = result?.confidence_score ?? null;
  const signalDirection = signalDirectionLevel(confidenceScore);
  const firstError = result?.errors?.[0];
  const snapshot = result?.snapshot ?? {};
  const analyzedSymbol = typeof snapshot.symbol === "string" ? snapshot.symbol : symbol;
  const analyzedSymbolName = getAnalyzeSymbolName(result, snapshot);
  const analyzedDisplayName = analyzedSymbolName ? `${analyzedSymbolName} ${analyzedSymbol}` : analyzedSymbol;
  const riskStateLabel = typeof result?.risk_state_label === "string" ? result.risk_state_label : "狀態未明";
  const observationConditions: string[] = Array.isArray(result?.observation_conditions)
    ? result.observation_conditions.filter((item): item is string => typeof item === "string")
    : [];
  const disciplineTriggers: string[] = Array.isArray(result?.discipline_triggers)
    ? result.discipline_triggers.filter((item): item is string => typeof item === "string")
    : [];
  const actionPlan = result?.action_plan ?? null;
  const positionPlan = getPositionPlan(result);
  const flags = result?.red_flags ?? positionPlan?.red_flags ?? actionPlan?.red_flags ?? [];
  const veto = flags.some(flag => flag.severity === "veto");
  const indicators = result?.technical_indicators;
  const actionPlanTargetZone: string | null =
    typeof actionPlan?.target_zone === "string" ? actionPlan.target_zone : null;
  const actionPlanDefenseLine: string | null =
    typeof actionPlan?.defense_line === "string" ? actionPlan.defense_line : null;
  const actionPlanMomentumExpectation: string | null =
    typeof actionPlan?.momentum_expectation === "string" ? actionPlan.momentum_expectation : null;
  const actionPlanSuggestedPositionSize: string | null =
    typeof actionPlan?.suggested_position_size === "string" ? actionPlan.suggested_position_size : null;
  const actionPlanUpgradeTriggers = Array.isArray(actionPlan?.upgrade_triggers)
    ? actionPlan.upgrade_triggers.filter((item): item is string => typeof item === "string")
    : undefined;
  const actionPlanDowngradeTriggers = Array.isArray(actionPlan?.downgrade_triggers)
    ? actionPlan.downgrade_triggers.filter((item): item is string => typeof item === "string")
    : undefined;
  const riskReference: unknown = result?.risk_control_reference?.reference;
  const riskControlReferenceText: string | null =
    typeof riskReference === "string" ? riskReference : actionPlanDefenseLine;
  const riskReferenceRows: Array<{ label: string; value: string; wide?: boolean; strong?: boolean }> = [];
  if (!positionPlan && actionPlanTargetZone) riskReferenceRows.push({ label: "觀察區間", value: actionPlanTargetZone, strong: true });
  if (riskControlReferenceText)
    riskReferenceRows.push({ label: "風險控制參考", value: riskControlReferenceText, strong: true });
  if (actionPlanMomentumExpectation)
    riskReferenceRows.push({ label: "動能預期", value: actionPlanMomentumExpectation, wide: true });
  if (!positionPlan && !veto && actionPlanSuggestedPositionSize)
    riskReferenceRows.push({ label: "部位規模參考", value: actionPlanSuggestedPositionSize, wide: true });
  const riskReferenceContent: ReactNode = riskReferenceRows.map((row) => (
    <div key={row.label} className={row.wide ? "col-span-2" : undefined}>
      <p className="text-xs text-text-muted">{String(row.label)}</p>
      <p className={`text-sm text-text-primary ${row.strong ? "font-medium" : ""}`}>{String(row.value)}</p>
    </div>
  ));

  const observationContent: ReactNode =
    observationConditions.length > 0 ? (
      <div>
        <p className="text-xs font-semibold text-text-muted mb-1.5">觀察條件</p>
        <ul className="space-y-1">
          {observationConditions.map((point, i) => (
            <li key={i} className="flex gap-1.5 text-sm text-text-primary">
              <span className="text-text-muted shrink-0">·</span>
              {String(point)}
            </li>
          ))}
        </ul>
      </div>
    ) : null;
  const disciplineContent: ReactNode =
    disciplineTriggers.length > 0 ? (
      <div>
        <p className="text-xs font-semibold text-text-muted mb-1.5">紀律觸發</p>
        <ul className="space-y-1">
          {disciplineTriggers.map((cond, i) => (
            <li key={i} className="flex gap-1.5 text-sm text-text-primary">
              <span className="text-rose-400 shrink-0">⚠</span>
              {String(cond)}
            </li>
          ))}
        </ul>
      </div>
    ) : null;
  const legacyActionPlanAction = result?.command_language_deprecated?.action_plan_action;
  const legacyActionPlanActionText = typeof legacyActionPlanAction === "string" ? legacyActionPlanAction : null;

  return (
    <div className="space-y-6">
      {firstError && (
        <div className="rounded-lg border border-red-200 bg-red-50 px-4 py-3 text-sm text-red-700">
          {formatAnalysisError(firstError)}
        </div>
      )}

      {result?.is_final === false && result.intraday_disclaimer && (
        <div className="rounded-lg border border-yellow-300 bg-yellow-50 px-4 py-3 text-sm text-yellow-800">
          {result.intraday_disclaimer}
        </div>
      )}

      <section className="overflow-hidden rounded-[14px] border border-border bg-surface-raised shadow-panel">
        <div className="border-b border-border-subtle px-4 py-4 md:px-6">
          <p className="text-[0.6875rem] font-semibold tracking-[0.14em] text-text-faint uppercase">研究入口</p>
          <div className="mt-2 flex flex-col gap-1 sm:flex-row sm:items-baseline sm:justify-between">
            <h2 className="text-lg font-semibold text-text-primary">執行確定性研究</h2>
            <p className="text-xs text-text-muted">由後端計算技術、籌碼、基本面與風險紀律，不呼叫外部模型。</p>
          </div>
        </div>

        <div className="grid gap-4 px-4 py-4 md:grid-cols-[minmax(220px,0.75fr)_minmax(0,1.25fr)] md:px-6 md:py-5">
          <label htmlFor="symbol" className="space-y-2">
            <span className="block text-xs font-medium text-text-muted">股票代碼</span>
            <input
              id="symbol"
              ref={symbolInputRef}
              value={symbol}
              onChange={(e) => setSymbol(e.target.value)}
              onKeyDown={(e) => e.key === "Enter" && !loading && handleAnalyze()}
              className="ui-input font-medium tabular-nums"
              placeholder="例如 2330.TW 或 6488.TWO"
              disabled={loading}
            />
            <span className="block text-xs leading-relaxed text-text-faint">
              僅支援上市與上櫃個股，例如 2330.TW、6488.TWO；不支援 ETF 分析。
            </span>
          </label>

          <div className="flex items-end">
            <button
              type="button"
              onClick={() => handleAnalyze()}
              disabled={loading}
              className="group flex min-h-[4.75rem] w-full items-start gap-3 rounded-[10px] bg-accent px-4 py-3 text-left text-accent-contrast shadow-panel transition-[opacity,transform] duration-150 hover:opacity-90 active:scale-[0.98] disabled:cursor-not-allowed disabled:opacity-50 motion-reduce:transform-none motion-reduce:transition-none"
            >
              <span className="mt-0.5 flex h-8 w-8 shrink-0 items-center justify-center rounded-lg bg-canvas/20 text-sm font-semibold">
                算
              </span>
              <span>
                <span className="block text-sm font-semibold text-accent-contrast">
                  {loading ? "分析計算中" : "開始分析"}
                </span>
                <span className="mt-1 block text-xs leading-relaxed opacity-80">
                  行情、技術指標、AVWAP 與風險紀律，結果可直接複製到外部 AI。
                </span>
              </span>
            </button>
          </div>
        </div>

        {result && (
          <div className="ui-refresh-highlight flex flex-col gap-3 border-t border-border-subtle bg-card-hover/35 px-4 py-3 sm:flex-row sm:items-center sm:justify-between md:px-6">
            <div className="min-w-0">
              <p className="truncate text-sm font-medium text-text-primary">{analyzedDisplayName}</p>
              <p className="mt-0.5 text-xs text-text-faint">確定性分析已更新，可複製資料進行外部研究。</p>
            </div>
            <PinSentinelButton symbol={analyzedSymbol} />
          </div>
        )}
      </section>

      {!result && !loading ? (
        <WorkspaceEmptyState
          eyebrow="Research ready"
          title="從一個明確標的開始"
          description="取得可回放的技術、籌碼與風險資料，協助研究投資候選標的；分析完成後可複製給外部 AI 深入研究。"
          meta="上市股票使用 .TW，上櫃股票使用 .TWO。"
          actions={
            <button
              type="button"
              onClick={() => {
                symbolInputRef.current?.focus();
              }}
              className="ui-button-secondary"
            >
              開始輸入標的
            </button>
          }
        />
      ) : (
        <section className="rounded-[14px] border border-border bg-surface-raised p-4 shadow-panel md:p-6">
          <div className="mb-1 flex items-center gap-2">
            <h2 className="text-sm font-semibold text-text-primary">{loading ? "研究進度" : "觀察與風險紀律"}</h2>
            {!veto && result?.action_plan_tag && ACTION_TAG_MAP[result.action_plan_tag] && (
              <span className={`text-sm font-medium ${ACTION_TAG_MAP[result.action_plan_tag].color}`}>
                {ACTION_TAG_MAP[result.action_plan_tag].emoji} {ACTION_TAG_MAP[result.action_plan_tag].label}
              </span>
            )}
          </div>
          <p className="mb-4 text-xs text-text-muted">
            {loading
              ? "完成後會先呈現技術資料與風險紀律，再補充其他研究面向。"
              : "用於評估是否納入觀察、等待條件與紀律觸發，不提供持股中的操作指令。"}
          </p>
          {loading ? (
            <div className="flex flex-col items-center justify-center gap-3 py-12 text-center">
              <div
                className="h-10 w-10 animate-spin rounded-full border-4 border-accent-soft border-t-accent"
                style={{ animationDuration: "1s" }}
              />
              <p className="text-sm font-medium text-text-primary">資料分析中</p>
              <p className="text-xs text-text-muted">正在取得最新數據並計算指標與風險紀律</p>
            </div>
          ) : result ? (
            actionPlan || positionPlan || flags.length || indicators ? (
              <div className="min-w-0 rounded-xl border border-border bg-card p-3 sm:p-4">
                <div className="space-y-4">
                  <div>
                    <p className="text-xs font-medium text-text-muted">目前標的</p>
                    <p className="mt-1 text-lg font-semibold text-text-primary">{analyzedDisplayName}</p>
                  </div>

                  <RiskBanner flags={flags} veto={veto} />
                  <div className="rounded-lg border border-border bg-card-hover/70 p-3">
                    <div className="grid gap-3 md:grid-cols-[minmax(0,1fr)_220px] md:items-center">
                      <div>
                        <div className="mb-1.5 flex flex-wrap items-center gap-2">
                          <p className="text-xs font-semibold text-text-muted">綜合訊號強度</p>
                          {signalDirection && (
                            <span
                              className={`rounded-full px-2 py-0.5 text-xs font-medium ${SIGNAL_DIRECTION_BADGE[signalDirection].cls}`}
                            >
                              {SIGNAL_DIRECTION_BADGE[signalDirection].label}
                            </span>
                          )}
                          {result.data_confidence != null && result.data_confidence < 60 && (
                            <span className="rounded-full bg-amber-100 px-2 py-0.5 text-xs font-medium text-amber-800">
                              資料不足 {result.data_confidence}%
                            </span>
                          )}
                        </div>
                        {result.cross_validation_note && (
                          <p className="text-xs text-text-muted">{result.cross_validation_note}</p>
                        )}
                      </div>
                      <div>
                        <div className="mb-1 flex items-baseline justify-between gap-3">
                          <span className="text-xs text-text-muted">訊號分數</span>
                          <span className="text-xl font-semibold text-text-primary">
                            {confidenceScore != null ? `${confidenceScore} / 100` : "—"}
                          </span>
                        </div>
                        <div className="h-2 rounded-full bg-border">
                          <div
                            className="h-2 rounded-full bg-accent"
                            style={{ width: `${Math.max(0, Math.min(confidenceScore ?? 0, 100))}%` }}
                          />
                        </div>
                      </div>
                    </div>
                  </div>

                  <div className="space-y-4">
                    {/* 段落一：風險狀態 */}
                    <div className="flex items-start justify-between gap-2">
                      <div className="flex-1">
                        <p className="text-xs text-text-muted">風險狀態</p>
                        <p className="text-sm font-medium text-text-primary">{veto ? "排雷紅燈觀望" : riskStateLabel}</p>
                      </div>
                      <div className="flex items-center gap-1.5 shrink-0">
                        {!result.is_final && (
                          <span className="rounded-full px-2 py-0.5 text-xs font-medium bg-amber-100 text-amber-800">
                            盤中版
                          </span>
                        )}
                      </div>
                    </div>

                    {/* 段落二：觀察條件 */}
                    {observationContent}

                    {/* 段落三：風險控制參考 */}
                    {positionPlan && (
                      <PositionRiskCards plan={positionPlan} isFinal={result.is_final} veto={veto}
                        targetZone={actionPlanTargetZone} reference={riskControlReferenceText} />
                    )}
                    <StockStructureChart
                      symbol={analyzedSymbol}
                      bars={indicators?.chart_bars?.length ? indicators.chart_bars : indicators?.recent_ohlcv}
                      observation={result.phase1_observation}
                      localAvwap={result.local_signals?.avwap}
                      plan={positionPlan}
                    />
                    {riskReferenceRows.length > 0 && (
                      <div className="rounded-lg bg-card-hover p-3 grid grid-cols-2 gap-2">
                        <p className="text-xs font-semibold text-text-muted col-span-2 mb-0.5">參考區間與風險控制</p>
                        {riskReferenceContent}
                      </div>
                    )}

                    {/* 段落四：紀律觸發 */}
                    {disciplineContent}

                    {/* 可收合：條件變化 */}
                    <TriggersSection
                      upgradeTriggers={actionPlanUpgradeTriggers}
                      downgradeTriggers={actionPlanDowngradeTriggers}
                    />
                    {legacyActionPlanActionText ? (
                      <details className="text-xs text-text-faint">
                        <summary className="cursor-pointer">相容欄位（secondary）</summary>
                        <p className="mt-1">action_plan.action: {legacyActionPlanActionText}</p>
                      </details>
                    ) : null}
                  </div>
                </div>

                {/* 免責聲明（移至底部） */}
                {result.intraday_disclaimer && (
                  <p className="mt-4 text-xs text-text-muted border-t border-border pt-2">
                    {result.intraday_disclaimer}
                  </p>
                )}
              </div>
            ) : observationConditions.length || disciplineTriggers.length ? (
              <div className="space-y-4">{observationContent}{disciplineContent}</div>
            ) : (
              <p className="text-sm text-text-faint">尚無可用觀察條件。</p>
            )
          ) : null}
        </section>
      )}

      {result?.local_signals && (
        <section aria-labelledby="local-signals-heading" className="rounded-[14px] border border-border bg-surface-raised p-4 shadow-panel md:p-6">
          <div className="mb-4 flex flex-wrap items-center justify-between gap-2">
            <h2 id="local-signals-heading" className="text-sm font-semibold text-text-primary">多維本地研究證據</h2>
            {result.local_signals.as_of_date && /^\d{4}-\d{2}-\d{2}$/.test(result.local_signals.as_of_date) && (
              <span className="text-xs text-text-muted">截至 {result.local_signals.as_of_date}</span>
            )}
          </div>
          <div className="grid gap-5 lg:grid-cols-3">
            {buildLocalSignalFacts(result.local_signals).map(({ title, rows }) => (
              <div key={title} className="min-w-0">
                <h3 className="mb-2 text-sm font-medium text-text-primary">{title}</h3>
                <dl className="divide-y divide-border-subtle text-xs">
                  {rows.map(([label, value]) => (
                    <div key={label} className="flex items-baseline justify-between gap-3 py-2 leading-relaxed">
                      <dt className="shrink-0 text-text-muted">{label}</dt>
                      <dd className="min-w-0 text-right tabular-nums text-text-primary [overflow-wrap:anywhere]">{value}</dd>
                    </div>
                  ))}
                </dl>
              </div>
            ))}
          </div>
        </section>
      )}

      {result && (result.technical_indicators || result.technical_profile || typeof snapshot.symbol === "string") && (
        <TechnicalIndicatorsPanel
          result={result}
          snapshot={snapshot}
          actions={
            <div className="min-w-0">
              <div className="flex flex-wrap gap-2">
                <button type="button" onClick={() => void handleCopyTechnicalIndicators("packet")}
                  className="min-h-10 rounded-lg bg-accent px-3 text-xs font-semibold text-accent-contrast">
                  複製客觀資料包
                </button>
                <button type="button" onClick={() => void handleCopyTechnicalIndicators("neutral")}
                  className="min-h-10 rounded-lg border border-border bg-card px-3 text-xs font-medium text-text-secondary hover:border-accent">
                  複製數據＋中立提問框
                </button>
                <button type="button" onClick={() => void handleCopyTechnicalIndicators("redTeam")}
                  className="min-h-10 max-w-full rounded-lg border border-amber-500/50 bg-amber-50 px-3 text-xs font-semibold text-amber-900 hover:border-amber-600 dark:bg-amber-950 dark:text-amber-200">
                  複製資料包＋反方挑刺 Prompt
                </button>
              </div>
              <p role="status" className="mt-1 text-xs text-text-muted">{technicalCopyStatus}</p>
            </div>
          }
        />
      )}
    </div>
  );
}
