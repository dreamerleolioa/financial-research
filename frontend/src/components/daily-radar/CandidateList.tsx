import type { DailyRadarCandidate } from "../../lib/dailyRadarTypes";
import { PinSentinelButton } from "../sentinel/PinSentinelButton";
import {
  formatBucketLabel,
  type CandidateRiskBadge,
  getCandidateRiskBadges,
  formatMembershipLabel,
  formatObservationHistory,
  formatSignalStatus,
  formatMediumTermObservation,
  getRepeatStatusClass,
  getBucketResearchThesis,
  getBucketInvalidationHint,
  getCandidateReasonHighlights,
  getCandidateWatchItems,
  getCandidateDisplayName,
  getCandidateQuote,
  getCandidateTrackingSummary,
  formatMetric,
  formatSignedPct,
  RESEARCH_STATUS_LABEL,
  formatScoreComparison,
  getCandidateDiscoverySources,
} from "../../features/daily-radar/presentation";

function ObservationScore({ score }: { score: number }) {
  return (
    <span className="rounded-md bg-accent-soft px-2 py-1 text-xs font-semibold tabular-nums text-accent">
      綜合評分 {Number.isFinite(score) ? Math.round(score) : "—"}
    </span>
  );
}

function RiskBadge({ risk }: { risk: CandidateRiskBadge }) {
  const tone = risk.tone === "critical"
    ? "border-red-400/50 bg-red-100 text-red-900 dark:bg-red-950 dark:text-red-200"
    : "border-orange-400/50 bg-orange-100 text-orange-900 dark:bg-orange-950 dark:text-orange-200";
  return (
    <span className={`inline-flex items-center gap-1.5 rounded-md border px-2 py-1 text-xs font-semibold ${tone}`}>
      <span aria-hidden="true" className="size-1.5 rounded-full bg-current" />
      {risk.text}
    </span>
  );
}

export function CandidateResearchCard({ candidate, riskBadges = getCandidateRiskBadges(candidate) }: {
  candidate: DailyRadarCandidate;
  riskBadges?: CandidateRiskBadge[];
}) {
  const reasons = getCandidateReasonHighlights(candidate);
  const watchItems = getCandidateWatchItems(candidate);
  const discoverySources = getCandidateDiscoverySources(candidate);

  return (
    <section className="rounded-xl border border-accent/30 bg-accent-soft/35 p-4">
      <div className="flex flex-wrap items-center gap-2">
        <ObservationScore score={candidate.observation_score} />
        {riskBadges.map(risk => <RiskBadge key={risk.text} risk={risk} />)}
        <span
          className={`rounded-full px-2.5 py-0.5 text-xs font-medium ${getRepeatStatusClass(candidate.repeat_status)}`}
        >
          {formatMembershipLabel(candidate)}
        </span>
        {formatSignalStatus(candidate) && <span className="text-xs text-text-secondary">{formatSignalStatus(candidate)}</span>}
        <span className="rounded-md bg-surface-raised/75 px-2 py-0.5 text-xs font-medium text-accent">
          {formatBucketLabel(candidate.primary_bucket)}候選
        </span>
      </div>
      {formatObservationHistory(candidate) && <p className="mt-2 text-xs text-text-muted">{formatObservationHistory(candidate)}</p>}
      {formatMediumTermObservation(candidate) && <p className="mt-2 text-xs text-text-secondary">{formatMediumTermObservation(candidate)}</p>}
      <p className="mt-2 text-xs font-medium text-accent">研究狀態：{RESEARCH_STATUS_LABEL[candidate.research_status ?? "data_pending"]}</p>
      {formatScoreComparison(candidate) && <p className="mt-2 text-xs text-text-secondary">{formatScoreComparison(candidate)}</p>}
      <p className="mt-2 text-xs text-text-muted">
        探索來源：{discoverySources.length ? discoverySources.join("、") : "此紀錄未提供探索來源"}
      </p>
      <h3 className="mt-3 text-base font-semibold text-text-primary">
        {formatBucketLabel(candidate.primary_bucket)}候選，僅供觀察追蹤
      </h3>
      <p className="mt-2 text-sm leading-relaxed text-text-secondary">
        {getBucketResearchThesis(candidate.primary_bucket)}
      </p>

      <div className="mt-4 grid gap-3 md:grid-cols-2">
        <div className="rounded-lg border border-border-subtle bg-card/80 px-3 py-3">
          <p className="text-xs font-semibold text-text-muted">本次入選原因</p>
          {reasons.length > 0 ? (
            <ul className="mt-2 space-y-2 text-sm leading-relaxed text-text-primary">
              {reasons.map((reason) => (
                <li key={reason} className="flex gap-2">
                  <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-accent" aria-hidden="true" />
                  <span>{reason}</span>
                </li>
              ))}
            </ul>
          ) : (
            <p className="mt-2 text-sm text-text-faint">尚未回傳可讀的入選原因。</p>
          )}
        </div>
        <div className="rounded-lg border border-border-subtle bg-card/80 px-3 py-3">
          <p className="text-xs font-semibold text-text-muted">隔日觀察點</p>
          <ul className="mt-2 space-y-2 text-sm leading-relaxed text-text-primary">
            {watchItems.map((item) => (
              <li key={item} className="flex gap-2">
                <span className="mt-2 h-1.5 w-1.5 shrink-0 rounded-full bg-positive" aria-hidden="true" />
                <span>{item}</span>
              </li>
            ))}
          </ul>
        </div>
      </div>

      <div className="mt-3 rounded-lg border border-border-subtle bg-card/80 px-3 py-3">
        <p className="text-xs font-semibold text-text-muted">失效條件</p>
        <p className="mt-2 text-sm leading-relaxed text-text-secondary">
          {getBucketInvalidationHint(candidate.primary_bucket)}
        </p>
      </div>
    </section>
  );
}

type RankedCandidate = { candidate: DailyRadarCandidate; rank: number };

const tiers = [
  { title: "優先觀察（今日前 3 檔）", first: 1, last: 3 },
  { title: "延伸觀察（#4～#5）", first: 4, last: 5 },
  { title: "其餘候選", first: 6, last: Infinity },
];

function CandidateRow({ candidate, rank, onSelectCandidate }: RankedCandidate & {
  onSelectCandidate: (candidate: DailyRadarCandidate) => void;
}) {
  const name = getCandidateDisplayName(candidate);
  const quote = getCandidateQuote(candidate);
  const riskBadges = getCandidateRiskBadges(candidate);
  const volumeRatio = formatMetric(quote.volumeRatio);
  const reasons = getCandidateReasonHighlights(candidate).slice(0, 2)
    .map(reason => reason.replace(/。$/, "")).join(" · ");
  return (
    <article data-daily-radar-candidate={candidate.symbol}
      className="grid min-w-0 gap-3 px-4 py-4 lg:grid-cols-[14rem_minmax(0,1fr)_13rem] lg:items-center">
      <div className="min-w-0">
        <button type="button" aria-haspopup="dialog" onClick={() => onSelectCandidate(candidate)}
          className="flex min-h-10 max-w-full flex-wrap items-baseline gap-x-2 text-left">
          <span className="font-mono text-xs text-accent">#{rank}</span>
          <strong className="break-words text-base text-text-primary">{name ?? candidate.symbol}</strong>
          {name && <span className="font-mono text-xs text-text-muted">{candidate.symbol}</span>}
        </button>
        <div className="flex flex-wrap gap-x-3 text-xs tabular-nums text-text-secondary">
          <span>收盤 {formatMetric(quote.close) ?? "—"}</span>
          <span>漲跌 {formatSignedPct(quote.changePct)}</span>
          <span>量比 {volumeRatio === null ? "—" : `${volumeRatio} 倍`}</span>
        </div>
      </div>
      <div className="min-w-0">
        <div className="flex flex-wrap items-center gap-2">
          <ObservationScore score={candidate.observation_score} />
          <span className="text-xs font-semibold text-accent">{formatBucketLabel(candidate.primary_bucket)}</span>
          <span className={`rounded-full px-2 py-0.5 text-xs ${getRepeatStatusClass(candidate.repeat_status)}`}>
            {formatMembershipLabel(candidate)}
          </span>
        </div>
        <p className="mt-1.5 text-sm font-medium text-text-primary">{reasons || getBucketResearchThesis(candidate.primary_bucket)}</p>
        <p className="mt-1 text-xs leading-relaxed text-text-muted">{getCandidateTrackingSummary(candidate)}</p>
      </div>
      <div className="flex flex-wrap items-center justify-between gap-2 lg:flex-col lg:items-end">
        <div className="flex flex-wrap gap-1 lg:justify-end">
          {riskBadges.length ? riskBadges.map(risk => <RiskBadge key={risk.text} risk={risk} />)
            : <span className="text-xs text-text-faint">未觸發明確風險</span>}
        </div>
        <div className="flex min-w-0 flex-wrap items-start gap-2 lg:justify-end">
          <PinSentinelButton symbol={candidate.symbol} compact />
          <button type="button" aria-haspopup="dialog" className="ui-button-secondary min-h-10 px-3 text-xs"
            onClick={() => onSelectCandidate(candidate)}>查看細節</button>
        </div>
      </div>
    </article>
  );
}

export function DailyRadarCandidateList({ candidates, onSelectCandidate }: {
  candidates: RankedCandidate[];
  onSelectCandidate: (candidate: DailyRadarCandidate) => void;
}) {
  if (!candidates.length) return (
    <p className="rounded-xl border border-border bg-surface-raised p-6 text-center text-sm text-text-muted">
      目前此分類沒有通過濾網的觀察候選。
    </p>
  );
  return (
    <section className="space-y-3">
      <div className="flex items-center justify-between">
        <div>
          <h2 className="text-base font-semibold text-text-primary">候選觀察清單</h2>
          <p className="mt-1 text-xs text-text-muted">依系統內部排序排列；排序不代表勝率或交易建議。</p>
        </div>
        <span className="ui-badge">共 {candidates.length} 筆</span>
      </div>
      {tiers.map(({ title, first, last }) => {
        const rows = candidates.filter(({ rank }) => rank >= first && rank <= last);
        if (!rows.length) return null;
        return (
          <section key={title} className="overflow-hidden rounded-xl border border-border bg-surface-raised shadow-panel">
            <h3 className={`border-b border-border-subtle px-4 py-2 text-sm font-semibold ${first === 1 ? "bg-accent-soft text-accent" : "bg-surface text-text-secondary"}`}>{title}</h3>
            <div className="divide-y divide-border-subtle">
              {rows.map(row => <CandidateRow key={row.candidate.symbol} {...row} onSelectCandidate={onSelectCandidate} />)}
            </div>
          </section>
        );
      })}
    </section>
  );
}
