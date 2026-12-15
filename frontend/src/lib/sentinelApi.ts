import { ApiError, requestJson } from "./apiClient";
import type { SentinelDeleteResponse, SentinelItem, SentinelListResponse } from "./sentinelTypes";

export function normalizeSentinelSymbol(symbol: string): string {
  return symbol.trim().toUpperCase();
}

export function isSupportedTaiwanStockSymbol(symbol: string): boolean {
  return /^[1-9][0-9]{3}\.(?:TW|TWO)$/.test(normalizeSentinelSymbol(symbol));
}

export function fetchSentinelList(signal?: AbortSignal) {
  return requestJson<SentinelListResponse>("/sentinel", { signal });
}

export function addSentinelSymbol(symbol: string) {
  return requestJson<SentinelItem>("/sentinel", {
    method: "POST",
    body: { symbol: normalizeSentinelSymbol(symbol) },
  });
}

export function deleteSentinelSymbol(symbol: string) {
  return requestJson<SentinelDeleteResponse>(`/sentinel/${encodeURIComponent(normalizeSentinelSymbol(symbol))}`, {
    method: "DELETE",
  });
}

export function formatSentinelError(error: unknown): string {
  const fallback = "釘選清單更新失敗，請稍後再試。";
  if (!(error instanceof ApiError) || ![404, 409, 422].includes(error.status)) return fallback;

  const body = error.detail;
  if (!body || typeof body !== "object") return fallback;
  const message = "message" in body ? body.message : "detail" in body ? body.detail : null;
  if (typeof message !== "string" || !/\p{Script=Han}/u.test(message)) return fallback;
  // Permit market suffixes and ETF in the stock validation message, never raw server codes.
  if (/[a-z_]/i.test(message.replace(/\.TWO?\b|\bETF\b/g, ""))) return fallback;
  return message.trim();
}
