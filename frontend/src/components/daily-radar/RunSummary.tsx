import { useState } from "react";
import {
  DAILY_RADAR_BUCKETS,
  type DailyRadarBucket,
  type DailyRadarCandidate,
  type DailyRadarRunResponse,
  type DailyRadarResearchStatus,
} from "../../lib/dailyRadarTypes";
import {
  BUCKET_LABEL,
  getBucketCounts,
  formatDate,
  formatRunStatusLabel,
  formatRunStatusHelper,
  formatDataSourceLabel,
  getFreshnessSummary,
  hasLaggingRunData,
  getRunStatusClass,
  RESEARCH_STATUS_LABEL,
} from "../../features/daily-radar/presentation";
import { DailyRadarCandidateList } from "./CandidateList";
import { DailyRadarDetailDrawer } from "./CandidateDetailDrawer";
import { WholeRunEmptyState } from "./QueryStates";
import { MarketContextCard } from "./MarketContextCard";
import { PoolSummary } from "./PoolSummary";

function DailyRadarBucketTabs({
  selectedBucket,
  counts,
  totalCount,
  onSelectBucket,
}: {
  selectedBucket: DailyRadarBucket | null;
  counts: Record<DailyRadarBucket, number>;
  totalCount: number;
  onSelectBucket: (bucket: DailyRadarBucket | null) => void;
}) {
  return (
    <div className="sticky top-14 z-20 bg-canvas/95 py-3 lg:top-0">
      <div className="overflow-x-auto rounded-[12px] border border-border bg-surface-raised p-1.5 shadow-panel">
        <div className="flex min-w-max gap-1.5" role="tablist" aria-label="候選觀察分類">
          <button
            type="button"
            role="tab"
            aria-selected={selectedBucket === null}
            onClick={() => onSelectBucket(null)}
            className={`inline-flex min-h-10 items-center rounded-[8px] px-3 text-left text-sm font-medium transition-[background-color,color,transform] duration-150 active:scale-[0.96] motion-reduce:transform-none ${
              selectedBucket === null
                ? "bg-accent text-accent-contrast"
                : "text-text-muted hover:bg-card-hover hover:text-text-primary"
            }`}
          >
            <span>全部候選</span>
            <span
              className={`ml-2 rounded-full px-2 py-0.5 text-xs ${
                selectedBucket === null ? "bg-black/10 text-current" : "bg-badge-neutral-bg text-badge-neutral-text"
              }`}
            >
              {totalCount}
            </span>
          </button>
          {DAILY_RADAR_BUCKETS.map((bucket) => {
            const active = selectedBucket === bucket;
            return (
              <button
                key={bucket}
                type="button"
                role="tab"
                aria-selected={active}
                onClick={() => onSelectBucket(bucket)}
                className={`inline-flex min-h-10 items-center rounded-[8px] px-3 text-left text-sm font-medium transition-[background-color,color,transform] duration-150 active:scale-[0.96] motion-reduce:transform-none ${
                  active
                    ? "bg-accent text-accent-contrast"
                    : "text-text-muted hover:bg-card-hover hover:text-text-primary"
                }`}
              >
                <span>{BUCKET_LABEL[bucket]}</span>
                <span
                  className={`ml-2 rounded-full px-2 py-0.5 text-xs ${
                    active ? "bg-black/10 text-current" : "bg-badge-neutral-bg text-badge-neutral-text"
                  }`}
                >
                  {counts[bucket]}
                </span>
              </button>
            );
          })}
        </div>
      </div>
    </div>
  );
}

function StaleRunDataNotice({ runDate, freshnessSummary }: { runDate: string; freshnessSummary: string }) {
  return (
    <section className="rounded-[14px] border border-amber-200 bg-amber-50 p-4 dark:border-amber-800 dark:bg-amber-950">
      <p className="text-sm font-semibold text-amber-900 dark:text-amber-200">資料日期落後掃描日</p>
      <p className="mt-2 text-sm leading-relaxed text-amber-800 dark:text-amber-300">
        掃描日 {formatDate(runDate)}。{freshnessSummary}
      </p>
    </section>
  );
}

export function RunSummary({ run }: { run: DailyRadarRunResponse }) {
  const [researchStatus, setResearchStatus] = useState<DailyRadarResearchStatus | "all">("all");
  const [selectedBucket, setSelectedBucket] = useState<DailyRadarBucket | null>(null);
  const [selectedCandidate, setSelectedCandidate] = useState<DailyRadarCandidate | null>(null);
  const dataDateEntries = Object.entries(run.data_dates);
  const freshnessSummary = getFreshnessSummary(run.run_date, run.data_dates);
  const laggingDates = hasLaggingRunData(run.run_date, run.data_dates);
  const shouldShowStaleNotice = run.status === "stale_data" || laggingDates;
  const bucketCounts = getBucketCounts(run.candidates);
  const visibleCandidates = run.candidates.map((candidate, index) => ({ candidate, rank: index + 1 }))
    .filter(({ candidate }) =>
      (!selectedBucket || candidate.primary_bucket === selectedBucket) &&
      (researchStatus === "all" || (candidate.research_status ?? "data_pending") === researchStatus));
  const pool = run.pool_summary;
  const selectedCount = pool?.state_counts.selected ?? run.candidates.length;
  const dates = Object.values(run.data_dates);
  const freshnessBadge = shouldShowStaleNotice ? "資料落後"
    : dates.length && dates.every(date => date === run.run_date) ? "資料日期一致" : "資料日期待確認";

  return (
    <>
      <details className="group rounded-xl border border-border bg-surface-raised shadow-panel">
        <summary className="flex cursor-pointer list-none flex-wrap items-center gap-x-4 gap-y-2 px-4 py-3 text-sm text-text-secondary">
          <span>最新掃描日 <strong className="tabular-nums text-text-primary">{formatDate(run.run_date)}</strong></span>
          <span title={formatRunStatusHelper(run.status)} className={`inline-flex items-center gap-1.5 font-medium ${getRunStatusClass(run.status)}`}>
            <span aria-hidden="true" className="size-2 rounded-full bg-current" />{formatRunStatusLabel(run.status)}
          </span>
          <span>入池 <strong className="tabular-nums">{selectedCount}</strong> 檔</span>
          <span className="ui-badge" title={freshnessSummary}>{freshnessBadge}</span>
          <span className="inline-flex items-center gap-1 text-xs font-medium text-accent sm:ml-auto">
            {pool ? `篩選漏斗（掃描 ${pool.input_record_count} → 入池 ${selectedCount} 檔）` : "資料日期與批次明細"}
            <span aria-hidden="true" className="group-open:rotate-180">▾</span>
          </span>
        </summary>
        <div className="space-y-3 border-t border-border-subtle p-3">
          {pool && <PoolSummary summary={pool} />}
          <h3 className="text-sm font-medium text-text-primary">資料來源日期</h3>
          {dataDateEntries.length ? (
            <dl className="grid gap-x-6 gap-y-2 text-sm sm:grid-cols-2">
              {dataDateEntries.map(([source, date]) => (
                <div key={source} className="flex flex-wrap justify-between gap-x-2 border-b border-border-subtle py-1">
                  <dt className="text-text-muted">{formatDataSourceLabel(source)}</dt>
                  <dd className="tabular-nums text-text-primary">{formatDate(date)}</dd>
                </div>
              ))}
            </dl>
          ) : <p className="text-sm text-text-muted">尚未收到資料日期。</p>}
        </div>
      </details>
      {shouldShowStaleNotice && <StaleRunDataNotice runDate={run.run_date}
        freshnessSummary={laggingDates ? freshnessSummary : "批次已標記為資料落後，請展開明細核對各來源。"} />}
      <MarketContextCard context={run.market_context} />
      <div className="flex flex-wrap items-center gap-3">
        <label htmlFor="radar-research-status" className="text-sm font-medium text-text-secondary">研究狀態</label>
        <select id="radar-research-status" value={researchStatus}
          onChange={(event) => setResearchStatus(event.target.value as DailyRadarResearchStatus | "all")}
          className="min-h-10 rounded-[8px] border border-border bg-surface-raised px-3 text-sm text-text-primary">
          <option value="all">全部研究狀態</option>
          {Object.entries(RESEARCH_STATUS_LABEL).map(([status, label]) => <option key={status} value={status}>{label}</option>)}
        </select>
        <span className="text-xs text-text-muted">等待整理的標的保留在候選池，可分開查看。</span>
      </div>
      {run.candidates.length === 0 ? (
        <WholeRunEmptyState />
      ) : (
        <>
          <DailyRadarBucketTabs
            selectedBucket={selectedBucket}
            counts={bucketCounts}
            totalCount={run.candidates.length}
            onSelectBucket={setSelectedBucket}
          />

          <DailyRadarCandidateList candidates={visibleCandidates} onSelectCandidate={setSelectedCandidate} />
        </>
      )}

      {selectedCandidate && (
        <DailyRadarDetailDrawer candidate={selectedCandidate} onClose={() => setSelectedCandidate(null)} />
      )}
    </>
  );
}
