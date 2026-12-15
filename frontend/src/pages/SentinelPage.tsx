import { useState, type FormEvent } from "react";
import { Link } from "react-router-dom";
import { WorkspaceEmptyState } from "../components/app-shell/WorkspaceEmptyState";
import { formatMetric, formatSignedPct } from "../features/daily-radar/presentation";
import { useSentinel } from "../hooks/useSentinel";
import { formatSentinelError, isSupportedTaiwanStockSymbol, normalizeSentinelSymbol } from "../lib/sentinelApi";
import type { SentinelItem } from "../lib/sentinelTypes";

const statuses = {
  alert: { label: "觸發警報", color: "bg-negative/10 text-negative" },
  watch: { label: "防守正常", color: "bg-accent-soft text-accent" },
  data_gap: { label: "資料待補", color: "bg-badge-neutral-bg text-badge-neutral-text" },
};

function severity(item: SentinelItem) {
  if (item.status !== "alert") return 0;
  return item.alerts.some(alert => alert.severity === "critical") ? 2 : 1;
}

function DefenseMetrics({ item }: { item: SentinelItem }) {
  const { close, ma20, institutional_net_shares: net, institutional_sell_volume_pct: sellPct } = item;
  // The displayed percentage is rounded. Only the server compares unrounded shares to volume.
  const heavySelling = item.alerts.some(alert => alert.code === "institutional_net_selling");
  const comparable = close !== null && ma20 !== null;
  return (
    <dl className="col-span-full grid min-w-0 grid-cols-2 gap-4 border-t border-border-subtle pt-4 text-xs text-text-muted tabular-nums sm:grid-cols-3 xl:grid-cols-[1fr_1fr_1.2fr_2fr_2.6fr]">
      <div>
        <dt>收盤價</dt>
        <dd className="mt-1 text-base font-semibold text-text-primary">{formatMetric(close) ?? "—"}</dd>
      </div>
      <div>
        <dt>漲跌幅</dt>
        <dd className="mt-1 text-base font-semibold text-text-primary">{formatSignedPct(item.change_pct)}</dd>
      </div>
      <div>
        <dt>MA20</dt>
        <dd className="mt-1 flex flex-wrap items-baseline gap-x-1.5">
          <span className="text-base font-semibold text-text-primary">{formatMetric(ma20) ?? "—"}</span>
          {comparable && (
            <span className={close < ma20 ? "text-negative" : "text-text-secondary"}>
              {close < ma20 ? "低於" : close === ma20 ? "持平" : "站上"}
            </span>
          )}
        </dd>
      </div>
      <div className="min-w-0">
        <dt>三大法人單日淨買賣超</dt>
        <dd className="mt-1 text-sm font-semibold text-text-primary">
          {net === null ? "—" : `${net > 0 ? "+" : ""}${formatMetric(net)} 股`}
          {sellPct !== null && (
            <span className={`mt-0.5 block text-xs ${heavySelling ? "text-negative" : "font-normal text-text-muted"}`}>
              賣超佔成交量 {sellPct}%
            </span>
          )}
        </dd>
      </div>
      <div className="col-span-2 space-y-1.5 xl:col-span-1">
        <dt className="sr-only">當日 AVWAP 支撐</dt>
        {item.avwap_freshness === "fresh" && item.avwap_anchors.length > 0 ? item.avwap_anchors.map(anchor => (
          <dd key={anchor.anchor_key} className="flex flex-wrap items-baseline justify-between gap-x-2">
            <span>{anchor.label}</span>
            <span className="text-text-primary">
              <strong className="mr-2 text-sm">{formatMetric(anchor.avwap)}</strong>
              {close === null ? "無收盤價可比對" : anchor.broken ? <span className="text-negative">失守</span> : "未失守"}
            </span>
          </dd>
        )) : <dd>尚無當日 AVWAP 快照</dd>}
      </div>
    </dl>
  );
}

function SentinelCard({ item, pending, onRemove }: {
  item: SentinelItem;
  pending: boolean;
  onRemove: (symbol: string) => Promise<unknown>;
}) {
  const [message, setMessage] = useState("");
  const status = statuses[item.status];
  const analyzePath = `/analyze?symbol=${encodeURIComponent(item.symbol)}`;

  async function remove() {
    setMessage("");
    try {
      await onRemove(item.symbol);
    } catch (error) {
      setMessage(formatSentinelError(error));
    }
  }

  return (
    <article className="ui-panel grid min-w-0 grid-cols-1 items-center gap-4 break-words p-4 sm:p-5 md:grid-cols-[minmax(0,1fr)_auto]">
      <div className="flex min-w-0 flex-wrap items-center gap-2">
        <h3 className="min-w-0 text-lg font-semibold">
          <Link className="hover:text-accent hover:underline" to={analyzePath}>
            {item.name && <span className="mr-2">{item.name}</span>}
            <span className="font-mono text-base">{item.symbol}</span>
          </Link>
        </h3>
        <span className={`ui-badge ${status.color}`}>{status.label}</span>
      </div>
      <DefenseMetrics item={item} />
      {item.alerts.length > 0 && (
        <ul aria-label="風險警報" className="col-span-full grid min-w-0 gap-2 sm:grid-cols-2">
          {item.alerts.map(alert => (
            <li key={alert.code} className={`min-w-0 rounded-lg border-l-2 px-3 py-2 ${alert.severity === "critical"
              ? "border-negative bg-negative/10 text-red-800 dark:text-red-300"
              : "border-amber-500 bg-amber-500/10 text-amber-800 dark:text-amber-300"}`}>
              <p className="text-sm font-semibold">{alert.label}</p>
              <p className="mt-0.5 text-xs leading-relaxed text-text-secondary">{alert.detail}</p>
            </li>
          ))}
        </ul>
      )}
      <div className="min-w-0 md:col-start-2 md:row-start-1">
        <div className="flex flex-wrap items-center gap-2">
          <Link className="ui-button-secondary flex-1 px-3 text-xs md:flex-none" to={analyzePath}>前往分析</Link>
          <button type="button" className="ui-button-secondary flex-1 px-3 text-xs md:flex-none"
            disabled={pending} onClick={remove}>移除釘選</button>
        </div>
        {message && <p role="alert" className="mt-1 max-w-56 text-xs text-negative">{message}</p>}
      </div>
    </article>
  );
}

export default function SentinelPage() {
  const {
    items, count, maxSymbols, isFull, asOfDate, isLoading, isError, refetch,
    pinSymbol, unpinSymbol, pendingSymbols,
  } = useSentinel();
  const [input, setInput] = useState("");
  const [message, setMessage] = useState("");
  const symbol = normalizeSentinelSymbol(input);
  const pending = pendingSymbols.has(symbol);

  async function add(event: FormEvent<HTMLFormElement>) {
    event.preventDefault();
    if (isFull || pending) return;
    if (!isSupportedTaiwanStockSymbol(symbol)) {
      setMessage("僅支援台灣上市與上櫃個股，請輸入 2330.TW 或 6488.TWO 等完整代碼。");
      return;
    }
    setMessage("");
    try {
      await pinSymbol(symbol);
      setInput("");
    } catch (error) {
      setMessage(formatSentinelError(error));
    }
  }

  if (isLoading) return <p role="status" className="text-sm text-text-muted">正在讀取釘選清單…</p>;
  if (isError) {
    return (
      <div role="alert" className="ui-panel flex flex-wrap items-center justify-between gap-3 p-5">
        <p className="text-sm text-negative">暫時無法讀取釘選清單，請稍後再試。</p>
        <button type="button" onClick={() => void refetch()} className="ui-button-secondary">重新讀取</button>
      </div>
    );
  }

  const sorted = [...items].sort((a, b) => severity(b) - severity(a) || a.sort_order - b.sort_order);
  const summary = [
    { label: "觸發風險警報", status: "alert", color: "text-negative" },
    { label: "防守正常", status: "watch", color: "text-accent" },
    { label: "資料待補", status: "data_gap", color: "text-text-muted" },
  ];

  return (
    <div className="min-w-0 space-y-5">
      <header className="flex flex-wrap items-end justify-between gap-4">
        <div>
          <div className="flex flex-wrap items-center gap-3">
            <h2 className="text-2xl font-semibold tracking-tight md:text-3xl">釘選哨兵</h2>
            <span className="ui-badge tabular-nums" aria-live="polite">已釘選 {count} / {maxSymbols} 檔</span>
          </div>
          <p className="mt-2 text-sm text-text-muted tabular-nums">資料基準日：{asOfDate ?? "尚無本地盤後資料"}</p>
        </div>
        <form onSubmit={add} className="w-full min-w-0 sm:max-w-sm">
          <label htmlFor="sentinel-symbol" className="text-xs font-medium text-text-muted">股票代碼</label>
          <div className="mt-1.5 flex gap-2">
            <input id="sentinel-symbol" value={input} className="ui-input min-w-0 flex-1 tabular-nums"
              placeholder="2330.TW 或 6488.TWO" autoComplete="off" spellCheck={false}
              disabled={pending || isFull} onChange={event => { setInput(event.target.value); setMessage(""); }} />
            <button type="submit" className="ui-button-primary shrink-0" disabled={pending || isFull}>加入釘選</button>
          </div>
          {message && <p role="alert" className="mt-2 break-words text-sm text-negative">{message}</p>}
          {isFull && <p role="status" className="mt-2 text-sm text-text-secondary">已達 {maxSymbols} 檔上限，請先移除既有釘選。</p>}
        </form>
      </header>

      <dl className="grid grid-cols-3 gap-2 sm:gap-4">
        {summary.map(({ label, status, color }) => (
          <div key={status} className="flex flex-col justify-between gap-1 rounded-xl border border-border bg-card px-2 py-3 sm:flex-row sm:items-center sm:px-4">
            <dt className="text-xs font-medium text-text-secondary sm:text-sm">{label}</dt>
            <dd className={`text-2xl font-semibold tabular-nums ${color}`}>{items.filter(item => item.status === status).length}</dd>
          </div>
        ))}
      </dl>

      {sorted.length === 0 ? (
        <WorkspaceEmptyState
          title="尚未釘選標的"
          description="在上方輸入股票代碼，或從盤後觀察雷達和個股分析結果一鍵釘選，追蹤每日收盤後的風險變化。"
          actions={<>
            <Link className="ui-button-primary" to="/daily-radar">前往盤後觀察雷達</Link>
            <Link className="ui-button-secondary" to="/analyze">前往個股分析</Link>
          </>}
        />
      ) : (
        <section aria-label="釘選標的" className="min-w-0 space-y-3">
          {sorted.map(item => (
            <SentinelCard key={item.symbol} item={item} pending={pendingSymbols.has(item.symbol)} onRemove={unpinSymbol} />
          ))}
        </section>
      )}
    </div>
  );
}
