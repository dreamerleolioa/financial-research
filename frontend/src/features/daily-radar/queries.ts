import { keepPreviousData, useQuery } from "@tanstack/react-query";
import {
  fetchDailyRadarEarlyFlash,
  fetchDailyRadarMonthlyCalibration,
  fetchDailyRadarValidation,
  fetchLatestDailyRadarRun,
  isNoPublicDailyRadarRunUnavailableError,
} from "../../lib/dailyRadarApi";

export const dailyRadarKeys = {
  latest: ["daily-radar", "latest"] as const,
  earlyFlash: ["daily-radar", "early-flash"] as const,
  validation: ["daily-radar", "validation"] as const,
  monthlyCalibration: ["daily-radar", "monthly-calibration"] as const,
};

export function useDailyRadarValidationQuery(enabled: boolean, lookbackDays = 90) {
  return useQuery({
    queryKey: [...dailyRadarKeys.validation, lookbackDays],
    queryFn: ({ signal }) => fetchDailyRadarValidation(signal, lookbackDays),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 300_000,
    retry: 1,
  });
}

export function useDailyRadarMonthlyCalibrationQuery(month: string | null, enabled: boolean) {
  return useQuery({
    queryKey: [...dailyRadarKeys.monthlyCalibration, month],
    queryFn: ({ signal }) => fetchDailyRadarMonthlyCalibration(month, signal),
    enabled,
    placeholderData: keepPreviousData,
    staleTime: 300_000,
    retry: false,
  });
}

export function useDailyRadarEarlyFlashQuery() {
  return useQuery({
    queryKey: dailyRadarKeys.earlyFlash,
    queryFn: ({ signal }) => fetchDailyRadarEarlyFlash(signal),
    staleTime: 60_000,
    retry: 1,
  });
}

export function useLatestDailyRadarQuery() {
  return useQuery({
    queryKey: dailyRadarKeys.latest,
    queryFn: async ({ signal }) => {
      try {
        return await fetchLatestDailyRadarRun({}, signal);
      } catch (error) {
        if (isNoPublicDailyRadarRunUnavailableError(error)) return null;
        throw error;
      }
    },
    staleTime: 60_000,
    retry: 1,
  });
}
