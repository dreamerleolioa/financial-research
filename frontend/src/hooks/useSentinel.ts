import { useMutation, useMutationState, useQuery, useQueryClient } from "@tanstack/react-query";
import { getToken } from "../lib/auth";
import { addSentinelSymbol, deleteSentinelSymbol, fetchSentinelList } from "../lib/sentinelApi";
import type { SentinelDeleteResponse, SentinelItem, SentinelListResponse } from "../lib/sentinelTypes";
import { useAuth } from "../stores/auth";

const sentinelKey = ["sentinel"] as const;

export function useSentinel() {
  const { token } = useAuth();
  const client = useQueryClient();
  const query = useQuery({
    queryKey: sentinelKey,
    queryFn: ({ signal }) => fetchSentinelList(signal),
    retry: 1,
  });

  // The list, drawer and analysis page may observe the same in-flight mutation.
  const pending = useMutationState({
    filters: { mutationKey: sentinelKey, status: "pending" },
    select: mutation => mutation.state.variables as string,
  });

  // AuthProvider clears the cache on account changes. A pending write can outlive that cache.
  function isCurrentAccount() {
    return token !== null && token === getToken();
  }

  function updateList(result: SentinelItem | SentinelDeleteResponse) {
    if (!isCurrentAccount()) return;
    client.setQueryData<SentinelListResponse>(sentinelKey, current => {
      if (!current) return;
      const items = current.items.filter(item => item.symbol !== result.symbol);
      if ("deleted" in result) {
        if (!result.deleted) return current;
      } else {
        // Avoid combining prices from two trading days while the list refreshes.
        if (result.as_of_date !== current.as_of_date) return current;
        items.push(result);
      }
      return { ...current, items, count: items.length };
    });
  }

  const mutationOptions = {
    mutationKey: sentinelKey,
    onSuccess: updateList,
    onSettled: () => {
      // Also reconcile conflicts and pins removed by another tab.
      if (isCurrentAccount()) return client.invalidateQueries({ queryKey: sentinelKey });
    },
  };
  const pin = useMutation({
    ...mutationOptions,
    mutationFn: (symbol: string) => {
      if (!isCurrentAccount()) throw new Error();
      return addSentinelSymbol(symbol);
    },
  });
  const unpin = useMutation({
    ...mutationOptions,
    mutationFn: (symbol: string) => {
      if (!isCurrentAccount()) throw new Error();
      return deleteSentinelSymbol(symbol);
    },
  });

  const items = query.data?.items ?? [];
  const count = query.data?.count ?? 0;
  const maxSymbols = query.data?.max_symbols ?? 20;
  return {
    items,
    pinnedSymbols: new Set(items.map(item => item.symbol)),
    count,
    maxSymbols,
    isFull: count >= maxSymbols,
    asOfDate: query.data?.as_of_date ?? null,
    isLoading: query.isPending,
    isError: query.isError,
    error: query.error,
    pinSymbol: pin.mutateAsync,
    unpinSymbol: unpin.mutateAsync,
    pendingSymbols: new Set(pending),
    refetch: query.refetch,
  };
}
