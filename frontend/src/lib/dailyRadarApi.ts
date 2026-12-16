import type {
  DailyRadarBucket,
  DailyRadarEarlyFlashResponse,
  DailyRadarMonthlyCalibrationResponse,
  DailyRadarRunResponse,
  DailyRadarSymbolHistoryItem,
  DailyRadarValidationResponse,
} from "./dailyRadarTypes";
import { apiUrl, requestJson } from "./apiClient";

const NO_PUBLIC_DAILY_RADAR_RUN_DETAIL = "No public Daily Radar run is available.";

export interface DailyRadarRunQuery {
  market?: string | null;
  bucket?: DailyRadarBucket | null;
  limit?: number | null;
}

export interface DailyRadarSymbolHistoryQuery extends DailyRadarRunQuery {
  lookback_days?: number | null;
}

type DailyRadarQuery = DailyRadarRunQuery | DailyRadarSymbolHistoryQuery;

export interface DailyRadarDisplayError {
  message: string;
  status?: number;
  detail?: unknown;
}

export class DailyRadarApiError extends Error implements DailyRadarDisplayError {
  status?: number;
  detail?: unknown;

  constructor(message: string, options: { status?: number; detail?: unknown } = {}) {
    super(message);
    this.name = "DailyRadarApiError";
    this.status = options.status;
    this.detail = options.detail;
  }
}

export function toDailyRadarDisplayError(error: unknown): DailyRadarDisplayError {
  if (error instanceof DailyRadarApiError) {
    return {
      message: "Daily Radar 觀察資料讀取失敗，請稍後再試。",
      status: error.status,
      detail: error.detail,
    };
  }
  return { message: "Daily Radar 觀察資料讀取失敗，請稍後再試。" };
}

export function isNoPublicDailyRadarRunUnavailableError(error: unknown): boolean {
  return (
    error instanceof DailyRadarApiError && error.status === 404 && error.detail === NO_PUBLIC_DAILY_RADAR_RUN_DETAIL
  );
}

export async function fetchDailyRadarValidation(signal?: AbortSignal, lookbackDays = 90): Promise<DailyRadarValidationResponse> {
  return requestDailyRadar<DailyRadarValidationResponse>(
    apiUrl("/daily-radar/validation", lookbackDays === 90 ? {} : { lookback_days: lookbackDays }), signal);
}

export function fetchDailyRadarMonthlyCalibration(month?: string | null, signal?: AbortSignal) {
  return requestJson<DailyRadarMonthlyCalibrationResponse>("/daily-radar/calibration/monthly", {
    auth: true,
    query: month ? { month } : undefined,
    signal,
  });
}

export function fetchDailyRadarEarlyFlash(signal?: AbortSignal) {
  return requestDailyRadar<DailyRadarEarlyFlashResponse>(apiUrl("/daily-radar/early-flash"), signal);
}

export async function fetchLatestDailyRadarRun(
  query: DailyRadarRunQuery = {},
  signal?: AbortSignal,
): Promise<DailyRadarRunResponse> {
  return requestDailyRadar<DailyRadarRunResponse>(buildDailyRadarUrl("/daily-radar/latest", query), signal);
}

export async function fetchDailyRadarRunByDate(
  runDate: string,
  query: DailyRadarRunQuery = {},
): Promise<DailyRadarRunResponse> {
  return requestDailyRadar<DailyRadarRunResponse>(
    buildDailyRadarUrl(`/daily-radar/${encodeURIComponent(runDate)}`, query),
  );
}

export async function fetchDailyRadarSymbolHistory(
  symbol: string,
  query: DailyRadarSymbolHistoryQuery = {},
): Promise<DailyRadarSymbolHistoryItem[]> {
  return requestDailyRadar<DailyRadarSymbolHistoryItem[]>(
    buildDailyRadarUrl(`/daily-radar/symbol/${encodeURIComponent(symbol)}`, query),
  );
}

function buildDailyRadarUrl(pathname: string, query: DailyRadarQuery): string {
  return apiUrl(pathname, query as Record<string, string | number | boolean | null | undefined>);
}

async function requestDailyRadar<T>(url: string, signal?: AbortSignal): Promise<T> {
  const response = await fetch(url, { signal });
  if (!response.ok) {
    throw await dailyRadarErrorFromResponse(response);
  }
  return response.json() as Promise<T>;
}

async function dailyRadarErrorFromResponse(response: Response): Promise<DailyRadarApiError> {
  const payload = await readDailyRadarErrorPayload(response);
  const detail = extractErrorDetail(payload);
  const message =
    typeof detail === "string" && detail.trim()
      ? detail
      : `Daily Radar 觀察資料讀取失敗（狀態碼 ${response.status}）。`;
  return new DailyRadarApiError(message, { status: response.status, detail });
}

async function readDailyRadarErrorPayload(response: Response): Promise<unknown> {
  const contentType = response.headers.get("content-type") ?? "";
  if (!contentType.includes("application/json")) return null;
  try {
    return await response.json();
  } catch {
    return null;
  }
}

function extractErrorDetail(payload: unknown): unknown {
  if (payload && typeof payload === "object" && "detail" in payload) {
    return (payload as { detail: unknown }).detail;
  }
  return payload;
}
