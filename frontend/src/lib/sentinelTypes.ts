export interface SentinelAlert {
  code: string;
  severity: "critical" | "warning";
  label: string;
  detail: string;
}

export interface SentinelAvwapAnchor {
  anchor_key: "swing_low_60d" | "high_volume_60d";
  label: string;
  avwap: number;
  anchor_date: string | null;
  broken: boolean;
}

export interface SentinelItem {
  symbol: string;
  name: string | null;
  sort_order: number;
  created_at: string;
  as_of_date: string | null;
  close: number | null;
  previous_close: number | null;
  change_pct: number | null;
  ma20: number | null;
  volume: number | null;
  avwap_freshness: "fresh" | "missing";
  avwap_anchors: SentinelAvwapAnchor[];
  institutional_net_shares: number | null;
  institutional_sell_volume_pct: number | null;
  red_flags: Record<string, unknown>[];
  alerts: SentinelAlert[];
  status: "alert" | "watch" | "data_gap";
}

export interface SentinelListResponse {
  max_symbols: number;
  count: number;
  as_of_date: string | null;
  items: SentinelItem[];
}

export interface SentinelDeleteResponse {
  deleted: boolean;
  symbol: string;
}
