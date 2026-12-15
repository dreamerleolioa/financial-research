import type { DailyRadarTracePayload } from "../../lib/dailyRadarTypes";
import {
  formatBackgroundFreshness, formatMetric, formatSignedPct, relativeChangePct, toFiniteNumber, traceRecord,
} from "../../features/daily-radar/presentation";

const regimes: Record<string, string> = { constructive: "趨勢偏強", neutral: "中性觀察", risk_off: "風險偏高" };
const volatility: Record<string, string> = { normal: "波動正常", stable: "波動平穩", elevated: "波動升高", high: "高波動" };
const marketRisks: Record<string, string> = {
  market_weakness: "大盤偏弱", market_context_stale: "大盤資料落後", market_context_missing: "大盤資料缺口",
  index_breadth_divergence: "指數與市場廣度背離",
};

function breadthPercent(group: unknown) {
  const ratio = toFiniteNumber(traceRecord(group).pct_above_ma20);
  return ratio !== null && ratio >= 0 && ratio <= 1 ? `${Math.round(ratio * 100)}%` : "—";
}

function position(above: unknown) {
  if (above === true) return "上方";
  if (above === false) return "下方";
  return "—";
}

export function MarketContextCard({ context }: { context: DailyRadarTracePayload }) {
  const root = traceRecord(context);
  const market = { ...root, ...traceRecord(root.market) };
  const close = toFiniteNumber(market.close);
  const change = relativeChangePct(close, toFiniteNumber(market.previous_close));
  const regime = regimes[String(market.regime)];
  const otc = traceRecord(market.otc_market);
  const breadth = traceRecord(market.breadth);
  const riskFlags = Array.isArray(market.market_risk_flags) ? market.market_risk_flags : [];
  const risks = [...new Set(riskFlags.map(flag => marketRisks[String(flag)] ?? "其他大盤風險"))];
  const hasIndicators = close !== null || regime || volatility[String(market.volatility_state)] ||
    typeof market.above_ma20 === "boolean" || typeof market.above_ma60 === "boolean" || riskFlags.includes("market_weakness");

  return (
    <section aria-label="今日大盤環境" className="rounded-xl border border-border bg-surface-raised px-4 py-3">
      <div className="flex flex-wrap items-baseline gap-x-3 gap-y-1">
        <h2 className="text-sm font-semibold text-text-primary">今日大盤環境</h2>
        {hasIndicators ? <>
          <span className="text-sm font-medium text-text-secondary">{String(market.index_symbol ?? "指數")} · {regime ?? "趨勢待確認"}</span>
          <span className="text-xs text-text-muted">{String(market.data_date ?? "—")} · {formatBackgroundFreshness(String(market.freshness))}</span>
        </> : <p className="text-sm text-text-muted">今日大盤環境資料尚未提供</p>}
      </div>
      {Boolean(hasIndicators) && <div className="mt-2 flex flex-wrap items-center gap-x-4 gap-y-1 text-sm tabular-nums text-text-secondary">
        <span>收盤 {formatMetric(close) ?? "—"}</span>
        <span>漲跌 {formatSignedPct(change)}</span>
        <span>MA20 {position(market.above_ma20)}</span>
        <span>MA60 {position(market.above_ma60)}</span>
        <span>{volatility[String(market.volatility_state)] ?? "波動待確認"}</span>
        {risks.map(risk => <strong key={risk} className="rounded bg-amber-100 px-2 py-0.5 text-xs text-amber-900 dark:bg-amber-950 dark:text-amber-300">{risk}</strong>)}
      </div>}
      {(otc.freshness === "fresh" || breadth.freshness === "fresh") && (
        <div className="mt-2 flex flex-wrap gap-x-4 gap-y-1 text-sm tabular-nums text-text-secondary">
          {otc.freshness === "fresh" && <span>櫃買 TPEX · {regimes[String(otc.regime)] ?? "趨勢待確認"}</span>}
          {breadth.freshness === "fresh" && (
            <span>站上 MA20 廣度：全市場 {breadthPercent(breadth.all)}（上市 {breadthPercent(breadth.TW)} / 上櫃 {breadthPercent(breadth.TWO)}）</span>
          )}
        </div>
      )}
    </section>
  );
}
