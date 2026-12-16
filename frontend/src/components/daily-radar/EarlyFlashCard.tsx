import { Link } from "react-router-dom";
import { formatBucketLabel } from "../../features/daily-radar/presentation";
import type { DailyRadarEarlyFlashResponse } from "../../lib/dailyRadarTypes";
import { percent } from "./ValidationHelpers";

type Review = NonNullable<DailyRadarEarlyFlashResponse["evening_review"]>;

function institutionalFlow(item: DailyRadarEarlyFlashResponse["candidates"][number]) {
  const net = item.institutional_net_shares;
  const parts = [`法人${net >= 0 ? "淨買超" : "淨賣超"} ${Math.abs(net).toLocaleString("zh-TW")} 股`];
  if ((item.foreign_buy_days ?? 0) > 0) parts.push(`外資連買 ${item.foreign_buy_days} 日`);
  if ((item.investment_trust_buy_days ?? 0) > 0) parts.push(`投信連買 ${item.investment_trust_buy_days} 日`);
  if (item.foreign_buy_days == null && item.investment_trust_buy_days == null
    && net > 0 && item.consecutive_buy_days > 0) {
    parts.push(`法人連買 ${item.consecutive_buy_days} 日`);
  }
  return parts.join(" · ");
}

function eventText(text: string) {
  return text.includes("_") ? "其他風險待確認" : text;
}

function EveningReview({ review }: { review: Review }) {
  return (
    <div className="mt-3 grid gap-3 text-sm md:grid-cols-3">
      {([
        ["通過覆核續留", review.retained],
        ["初版退榜", review.dropped],
        ["晚間新進 Top 5", review.newly_promoted],
      ] as const).map(([title, items]) => (
        <section key={title} className="min-w-0 rounded-lg bg-surface p-3">
          <h4 className="font-semibold">{title}</h4>
          {!items.length && <p className="mt-2 text-text-muted">無</p>}
          {items.map(item => (
            <p key={item.symbol} className="mt-2">
              <Link className="font-medium text-accent hover:underline" to={`/analyze?symbol=${encodeURIComponent(item.symbol)}`}>
                {item.symbol} {item.name}
              </Link>
              <span className="block text-xs text-text-secondary">
                {"reason" in item ? eventText(item.reason)
                  : `正式第 ${item.formal_rank} 名 · ${item.formal_score} 分${item.margin_crowding ? " · 融資偏擁擠" : ""}`}
              </span>
            </p>
          ))}
        </section>
      ))}
    </div>
  );
}

export function EarlyFlashCard({ flash, formalDate }: { flash: DailyRadarEarlyFlashResponse; formalDate?: string }) {
  if (flash.status !== "completed" || !flash.run_date) return null;
  if (flash.formal_published && flash.run_date !== formalDate) return null;
  const content = (
    <>
      <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-xs text-text-secondary">
        <span>{flash.run_date} · 站上 MA20</span>
        {([["TW", "上市"], ["TWO", "櫃買"]] as const).map(([market, label]) => {
          const breadth = flash.market_overview[market];
          return <span key={market}>{label} {percent(breadth?.pct_above_ma20, 100)}
            {breadth && `（${breadth.above_ma20}／${breadth.total} 檔）`}</span>;
        })}
      </div>
      {flash.formal_published && (flash.evening_review
        ? <EveningReview review={flash.evening_review} />
        : <p className="mt-3 text-sm text-text-muted">覆核明細尚未提供。</p>)}
      <h3 className="mt-4 text-sm font-medium text-text-secondary">初版焦點</h3>
      {!flash.candidates.length && <p className="mt-2 text-sm text-text-muted">本次沒有符合初版條件的股票。</p>}
      <ul className="mt-2 grid gap-2 md:grid-cols-2 xl:grid-cols-3">
        {flash.candidates.map(item => (
          <li key={item.symbol} className="min-w-0">
            <Link to={`/analyze?symbol=${encodeURIComponent(item.symbol)}`}
              className="block h-full rounded-lg border border-border bg-surface p-3 text-xs text-text-secondary hover:border-accent">
              <div className="flex flex-wrap items-baseline justify-between gap-1">
                <strong className="text-sm text-text-primary">{item.symbol} {item.name}</strong>
                <span className="font-semibold text-accent">初版觀察分 {item.early_score}</span>
              </div>
              <p className="mt-1">{formatBucketLabel(item.primary_bucket)}</p>
              <p className="mt-2 tabular-nums">收盤 {item.close} · {item.close < item.ma20 && item.prior_low_20d != null
                ? `前低防守位 ${item.prior_low_20d}` : `MA20 防守位 ${item.ma20}`}</p>
              <p className="mt-1">{institutionalFlow(item)}</p>
              {!!item.warnings.length && <div className="mt-2 flex flex-wrap gap-1">
                {item.warnings.map(warning => <span key={warning}
                  className="rounded bg-orange-100 px-2 py-1 font-medium text-orange-900 dark:bg-orange-950 dark:text-orange-200">
                  {eventText(warning)}
                </span>)}
              </div>}
            </Link>
          </li>
        ))}
      </ul>
    </>
  );
  if (flash.formal_published) {
    return (
      <details data-testid="early-flash-card" className="min-w-0 rounded-xl border border-border bg-surface-raised p-4">
        <summary className="cursor-pointer text-sm font-semibold text-text-secondary">查看今日 16:45 初版快報與 21:30 融資覆核差異</summary>
        {content}
      </details>
    );
  }
  return (
    <section data-testid="early-flash-card" className="min-w-0 rounded-xl border border-accent/40 bg-accent-soft p-4">
      <h2 className="font-semibold text-text-primary">16:45 法人＋量價初版快報（待 21:30 融資覆核定版）</h2>
      {content}
    </section>
  );
}
