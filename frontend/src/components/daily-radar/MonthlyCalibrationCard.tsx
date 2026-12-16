import { useEffect, useState } from "react";
import { useDailyRadarMonthlyCalibrationQuery } from "../../features/daily-radar/queries";
import type { MonthlyCalibrationTrackReport } from "../../lib/dailyRadarTypes";
import { COPY_STATUS_RESET_MS, writeClipboardText } from "../../lib/technicalIndicators";
import { panel, percent, selectClass } from "./ValidationHelpers";

const actions = new Map([
  ["keep_out_of_live_score", "維持不納入正式評分"],
  ["insufficient_sample_keep_current_tier", "樣本不足，維持目前層級"],
  ["review_for_demotion_or_context_only", "覆核是否降低層級或僅作背景參考"],
  ["retain_pending_human_review", "維持現況，等待人工覆核"],
]);

const checks = new Map([
  ["eligible", "符合調整條件"],
  ["insufficient_mature_months", "成熟月份不足"],
  ["replay_workload_limit_exceeded", "重播資料量超過上限"],
  ["baseline_replay_mismatch", "基準重播結果不一致"],
  ["validated_coverage_below_threshold", "驗證覆蓋率不足"],
  ["replay_coverage_below_threshold", "重播覆蓋率不足"],
  ["replay_ranking_pool_incomplete", "重播排名所需的候選池不完整"],
  ["insufficient_independent_samples", "獨立樣本不足"],
  ["insufficient_date_blocks", "可比較的日期區塊不足"],
  ["training_bootstrap_not_positive", "訓練期重抽樣未顯示穩定改善"],
  ["holdout_horizon_degraded", "保留期部分天期表現退步"],
]);

const checkLabel = (code: string) => checks.get(code) ?? "其他檢核項目";
const taipeiTime = new Intl.DateTimeFormat("sv-SE", {
  timeZone: "Asia/Taipei", year: "numeric", month: "2-digit", day: "2-digit",
  hour: "2-digit", minute: "2-digit", hourCycle: "h23",
});

function downloadReport(report: MonthlyCalibrationTrackReport) {
  const file = new Blob([report.report_markdown], { type: "text/markdown;charset=utf-8" });
  const link = document.createElement("a");
  link.href = URL.createObjectURL(file);
  link.download = `${report.report_month}-${report.track.replaceAll("_", "-")}.md`;
  link.click();
  setTimeout(() => URL.revokeObjectURL(link.href), 0);
}

function ReportContents({ report }: { report: MonthlyCalibrationTrackReport }) {
  const { summary, report_markdown: markdown } = report;
  const eligible = summary.automation_eligible;
  const reasons = [...new Set(summary.blocking_reasons.map(checkLabel))];
  const [copyStatus, setCopyStatus] = useState("");

  useEffect(() => {
    if (!copyStatus) return;
    const timer = setTimeout(() => setCopyStatus(""), COPY_STATUS_RESET_MS);
    return () => clearTimeout(timer);
  }, [copyStatus]);

  async function copyReport() {
    try {
      await writeClipboardText(markdown);
      setCopyStatus("已複製");
    } catch {
      setCopyStatus("複製失敗，請展開報告後手動複製。");
    }
  }

  return <>
    <p className="text-xs leading-relaxed text-text-muted">
      版本 {report.report_version ?? summary.report_version ?? "未提供"}<br />
      產出時間 <time dateTime={report.generated_at}>{taipeiTime.format(new Date(report.generated_at))}</time>（台北時間）
    </p>
    <p className="flex flex-wrap items-center gap-2">
      自動調權資格
      <span className={`rounded-full px-2 py-1 text-xs font-medium ${eligible == null
        ? "bg-surface-raised text-text-muted" : eligible ? "bg-positive/10 text-positive" : "bg-signal/10 text-signal"}`}>
        {eligible == null ? "未判定" : eligible ? "達標" : "尚未達標"}
      </span>
    </p>
    <dl className="grid grid-cols-2 gap-3 border-y border-border-subtle py-3 text-xs text-text-muted">
      <div><dt>已評估成熟月份</dt><dd className="text-sm text-text-primary">{summary.evaluated_months.length} 個月</dd></div>
      <div><dt>樣本數</dt><dd className="text-sm text-text-primary">{summary.sample_count == null ? "—" : `${summary.sample_count} 筆`}</dd></div>
      <div><dt>最低月驗證覆蓋率</dt><dd className="text-sm text-text-primary">{percent(summary.validated_coverage, 100)}</dd></div>
      <div><dt>重播覆蓋率</dt><dd className="text-sm text-text-primary">{percent(summary.replay_coverage, 100)}</dd></div>
    </dl>
    <p>建議處置：{summary.recommended_action
      ? actions.get(summary.recommended_action) ?? "請查看完整報告"
      : "未提供一致結論，請逐項覆核"}</p>
    {summary.decision_status && !summary.blocking_reasons.includes(summary.decision_status) &&
      <p>候選設定檢核：{checkLabel(summary.decision_status)}</p>}
    <p>未達標項目：{reasons.length ? reasons.join("、") : "未列出"}</p>
    <div className="flex flex-wrap items-center gap-2">
      <button type="button" className="ui-button-secondary" onClick={copyReport}>複製報告</button>
      <button type="button" className="ui-button-secondary" onClick={() => downloadReport(report)}>下載 .md</button>
      <span role="status" className="text-xs">{copyStatus}</span>
    </div>
    <details>
      <summary className="min-h-10 cursor-pointer py-2">展開完整報告（Markdown）</summary>
      <pre className="max-h-96 min-w-0 overflow-auto rounded-lg bg-surface-raised p-3 text-xs leading-relaxed whitespace-pre-wrap break-words [overflow-wrap:anywhere]">{markdown}</pre>
    </details>
  </>;
}

function Track({ title, report }: { title: string; report: MonthlyCalibrationTrackReport | null }) {
  return (
    <section aria-label={title} className="min-w-0 space-y-3 rounded-xl border border-border-subtle bg-surface p-3 text-sm leading-relaxed text-text-secondary [overflow-wrap:anywhere]">
      <h3 className="font-semibold text-text-primary">{title}</h3>
      {report ? <ReportContents key={`${report.report_month}:${report.generated_at}`} report={report} /> : <p>本月尚未保存這份報告。</p>}
    </section>
  );
}

export function MonthlyCalibrationCard() {
  const [open, setOpen] = useState(false);
  const [month, setMonth] = useState<string | null>(null);
  const query = useDailyRadarMonthlyCalibrationQuery(month, open);
  // Keep the selector in place while switching months, but never export the previous month's reports.
  const availableMonths = query.data?.available_months ?? [];
  const selectedMonth = query.data?.selected_month;
  const months = selectedMonth && !availableMonths.includes(selectedMonth)
    ? [...availableMonths, selectedMonth]
    : availableMonths;
  const current = query.isPlaceholderData || query.isError ? undefined : query.data;
  return (
    <details data-testid="monthly-calibration-card" className={panel} onToggle={event => setOpen(event.currentTarget.open)}>
      <summary className="min-h-10 cursor-pointer py-2 font-semibold text-text-primary">月度校準與規則覆核紀錄</summary>
      {open && <div className="mt-2 min-w-0 space-y-3 text-sm text-text-secondary">
        {months.length > 0 && (
          <label className="block text-xs text-text-muted">
            檢視校準月份
            <select aria-label="檢視校準月份" className={selectClass} value={month ?? selectedMonth ?? ""}
              onChange={event => setMonth(event.target.value)}>
              {months.map(value => <option key={value} value={value}>{value}</option>)}
            </select>
          </label>
        )}
        {(query.isPending || query.isPlaceholderData) && <p role="status">正在讀取月報…</p>}
        {query.isError && <div role="alert" className="space-y-2">
          <p>月報讀取失敗，請稍後重試。</p>
          <div className="flex flex-wrap gap-2">
            <button type="button" className="ui-button-secondary" onClick={() => void query.refetch()}>重新讀取月報</button>
            {month && <button type="button" className="ui-button-secondary" onClick={() => setMonth(null)}>回到最新月份</button>}
          </div>
        </div>}
        {current && (months.length === 0 ? <p>尚無已保存的月報。每月 6 日排程完成後，系統會自動保存報告。</p> : <>
          <p className="text-xs text-text-muted">任一候選設定符合條件即為達標。報告供人工覆核，不會自動變更權重。</p>
          <div className="grid min-w-0 gap-3 lg:grid-cols-2">
            <Track title="Daily Radar 規則覆核" report={current.daily_radar_rule_review} />
            <Track title="一般分析信心校準" report={current.general_analysis_calibration} />
          </div>
        </>)}
      </div>}
    </details>
  );
}
