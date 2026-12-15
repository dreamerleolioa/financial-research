import { useState } from "react";
import { useSentinel } from "../../hooks/useSentinel";
import { formatSentinelError, isSupportedTaiwanStockSymbol, normalizeSentinelSymbol } from "../../lib/sentinelApi";

interface PinSentinelButtonProps {
  symbol: string;
  compact?: boolean;
  className?: string;
}

export function PinSentinelButton(props: PinSentinelButtonProps) {
  const symbol = normalizeSentinelSymbol(props.symbol);
  if (!isSupportedTaiwanStockSymbol(symbol)) return null;
  return <SupportedPinButton key={symbol} {...props} symbol={symbol} />;
}

function SupportedPinButton({ symbol, compact, className = "" }: PinSentinelButtonProps) {
  const { pinnedSymbols, pendingSymbols, isLoading, isError, refetch, isFull, maxSymbols, pinSymbol, unpinSymbol } = useSentinel();
  const [message, setMessage] = useState("");
  const pinned = pinnedSymbols.has(symbol);
  const pending = pendingSymbols.has(symbol);
  const limited = !pinned && isFull;
  const title = limited
    ? `已達 ${maxSymbols} 檔上限，請先至釘選哨兵移除既有標的`
    : pinned ? "移除釘選" : "釘選哨兵";

  async function toggle() {
    setMessage("");
    if (isError) {
      const result = await refetch();
      if (result.isError) setMessage("無法讀取釘選清單，請稍後再試。");
      return;
    }
    try {
      await (pinned ? unpinSymbol(symbol) : pinSymbol(symbol));
    } catch (error) {
      setMessage(formatSentinelError(error));
    }
  }

  return (
    <div className={`min-w-0 max-w-full ${className}`}>
      <button
        type="button"
        data-testid={`pin-sentinel-${symbol}`}
        aria-pressed={pinned}
        aria-busy={pending || isLoading}
        title={isError ? "重新讀取釘選清單" : title}
        disabled={isLoading || pending || (limited && !isError)}
        onClick={toggle}
        className={`ui-button-secondary ${compact ? "px-3 text-xs" : ""} ${pinned ? "border-accent/40 bg-accent-soft text-accent" : ""}`}
      >
        {isError ? "重試釘選清單" : pinned ? "已釘選" : "釘選哨兵"}
      </button>
      {message && <p role="alert" className="mt-1 max-w-64 break-words text-xs text-negative">{message}</p>}
    </div>
  );
}
