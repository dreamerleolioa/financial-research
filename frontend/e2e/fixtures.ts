import type { Page, Route } from "@playwright/test";
import type { DailyRadarMonthlyCalibrationResponse, MonthlyCalibrationTrackReport } from "../src/lib/dailyRadarTypes";
import type { SentinelItem } from "../src/lib/sentinelTypes";

const API_ORIGIN = "http://127.0.0.1:8001";

export const testUser = {
  id: 1,
  email: "e2e@example.com",
  name: "E2E Researcher",
  avatar_url: null,
};

const chartDates = Array.from({ length: 112 }, (_, i) => new Date(Date.UTC(2026, 6, 16 - i)))
  .filter(day => day.getUTCDay() !== 0 && day.getUTCDay() !== 6)
  .map(day => day.toISOString().slice(0, 10))
  .reverse();

export const quickAnalyzeResult = {
  snapshot: {
    symbol: "3661.TW",
    current_price: 3100,
    market_current_price: 3120,
    market_current_price_source: "twse_mis",
    market_quote_time: "2026-07-16T10:25:30+08:00",
    market_day_open: 3075,
    market_day_high: 3155,
    market_day_low: 3050,
    price_limit_quote_price: 3120,
    price_limit_status: "limit_up",
    limit_up_price: 3120,
    limit_down_price: 2555,
    day_open: 3075,
    day_high: 3155,
    day_low: 3050,
    change_percent: 1.6,
    volume: 2380,
    data_date: "2026-07-16",
  },
  symbol_name: "世芯-KY",
  analysis: "",
  analysis_detail: null,
  cleaned_news: null,
  cleaned_news_quality: null,
  news_display_items: [],
  confidence_score: null,
  cross_validation_note: null,
  strategy_type: null,
  entry_zone: null,
  stop_loss: null,
  holding_period: null,
  action_plan_tag: "neutral",
  technical_indicators: {
    ma5: 3080,
    ma20: 3010,
    ma60: 2860,
    avg_volume_20: 2100,
    avg_volume_60: 1800,
    high_20d: 3180,
    low_20d: 2920,
    high_60d: 3240,
    low_60d: 2650,
    rsi14: 61,
    bias20: 2.99,
    return_5d_pct: 3.1, return_10d_pct: 4.8, return_20d_pct: 6.8, return_60d_pct: 14.2,
    prior_low_20d: 2920, prior_high_20d: 3180,
    distance_to_prior_low_20d_pct: 6.16, distance_to_prior_low_20d_atr: 2.05,
    distance_to_prior_high_20d_pct: -2.52, range_position_60d_pct: 76.27, distance_to_high_60d_pct: -4.32,
    input_context: { indicator_mode: "completed_daily", indicator_close_confirmed: true,
      volume_data_date: "2026-07-16", volume_state: "full_day" },
    chart_bars: chartDates.map((date, i) => {
      const close = i < 70 ? 2820 + i * 4 : 3100;
      return {
        date, close, open: close + (i % 3 === 0 ? 10 : -15), high: close + 20, low: close - 25,
        volume: i === 1 ? null : 1800 + (i % 9) * 100,
      };
    }),
    recent_ohlcv: ["03", "06", "07", "08", "09", "10", "13", "14", "15", "16"].map((day, index) => ({
      date: `2026-07-${day}`, open: index === 0 ? null : 3050, high: 3120, low: 3010, close: 3100,
      change_pct: index === 0 ? null : 0, volume: 2380, volume_ratio_20: 1.13,
    })),
    macd_bias: "bullish",
    atr: 88,
    ma20_slope_pct_5d: 1.234,
    ma60_slope_pct_10d: 2.345,
    indicator_data_date: "2026-07-16",
    indicator_previous_date: "2026-07-15",
    macd_trend_data_date: "2026-07-15",
    macd_hist: 2.293,
    macd_hist_previous: 2.126,
    macd_hist_change_1d: 0.167,
    obv: 597572897,
    obv_previous: 584037123,
    obv_change_1d: 13535774,
    obv_start_date: "2025-07-17",
    macd_hist_slope_pct_3d: -0.0456,
    macd_hist_trend: "bullish_fading",
    atr_pct_percentile_60d: 82.5,
    bollinger_bandwidth_percentile_60d: 77.5,
  },
  technical_profile: null,
  position_risk_plan: {
    entry_low: 3010, entry_high: 3080, chase_limit_price: 3208.5,
    stop_loss_price: 2914, stop_loss_basis: "atr_2x", stop_distance_pct: 6,
    risk_budget_pct: 1, conviction_cap_pct: 25, max_position_pct: 16.5,
    suggested_position_size: "上限 16.5%（單筆風險 1% ÷ 停損 6.0%）",
    red_flags: [], red_flag_penalty: 0,
  },
  action_plan: {
    action: "wait",
    target_zone: "3010 至 3080",
    defense_line: "跌破 3010 後重新評估",
    momentum_expectation: "量價同步才視為有效突破",
    conviction_level: "medium",
    suggested_position_size: "先觀察，不預設部位",
  },
  risk_state: "observe",
  risk_state_label: "等待確認",
  discipline_triggers: ["跌破 MA20 且量能放大"],
  observation_conditions: ["量縮回測 MA20", "突破前高並維持成交量"],
  risk_control_reference: {
    reference: "MA20 3010",
    reference_type: "ma20",
  },
  command_language_deprecated: {},
  institutional_flow_label: null,
  data_confidence: 88,
  is_final: true,
  intraday_disclaimer: null,
  errors: [],
  institutional_flow: {
    data_date: "2026-07-16", unit: "lots", foreign_net_1d: 120, foreign_net_5d: 450,
    trust_net_1d: 0, trust_net_5d: 30, dealer_net_1d: -15, dealer_net_5d: null,
    foreign_consecutive_buy_days: 3, trust_consecutive_buy_days: 0,
    consecutive_buy_days: 2, consecutive_sell_days: 0, margin_delta: -15, margin_balance_delta_pct: -1.2,
  },
  market_context: {
    index_symbol: "TAIEX", close: 23120, ma20: 22800, above_ma20: true, volatility_state: "normal",
    data_date: "2026-07-16", relative_strength_20d_pct: 4.2,
  },
  fundamental_data: { ttm_eps: 48, pe_current: 64.58, pe_percentile: 71, dividend_yield: 1.52 },
  shared_context: null,
  chip_stability_context: {
    source: "tdcc_weekly_major_holders", status: "fresh", as_of_date: "2026-07-10",
    thousand_lot_holder_ratio: 71.8, thousand_lot_holder_ratio_delta_pp: 0.32, caveats: [],
  },
  phase1_observation: {
    symbol: "3661.TW", data_date: "2026-07-15", dataset: "daily", adjustment_mode: "unadjusted",
    freshness: "fresh", missing_reason: null, source_granularity: "daily",
    source: { provider: "test", dataset: "daily", adjustment_mode: "unadjusted" }, data_quality: {},
    anchors: {
      swing_low_60d: { available: true, avwap: 2940 },
      breakout_20d: { available: true, avwap: 3090 },
      high_volume_60d: { available: false, avwap: 3500 },
    },
  },
};

export const radarRun = {
  run_date: "2026-07-16",
  status: "completed",
  data_dates: {
    ohlcv: "2026-07-16",
    technical_profile: "2026-07-16",
  },
  market_context: {
    market: {
      index_symbol: "TAIEX", regime: "constructive", close: 22440, previous_close: 22000,
      above_ma20: true, above_ma60: true, volatility_state: "normal",
      market_risk_flags: [], data_date: "2026-07-16", freshness: "fresh",
    },
  },
  candidates: [
    {
      symbol: "2330.TW",
      name: "台積電",
      primary_bucket: "support_retest",
      secondary_buckets: ["institutional_accumulation"],
      observation_score: 86,
      risk_labels: [],
      repeat_status: "new",
      explanation: "價格維持在關鍵均線附近，仍需確認隔日量價延續。",
      scoring_version: "e2e",
      rule_version: "e2e",
      bucket_scores: { support_retest: 62 },
      score_breakdown: {},
      input_snapshot: {
        ohlcv: { close: 1085, previous_close: 1050 },
        replay_input: { record: { price_history: chartDates.map((date, i) => ({
          date, close: i === 79 ? 1085 : 972 + i,
        })) } },
        indicators: { ma20: 1048, support_level: 1000, resistance_level: 1120, volume_ratio: 1.5 },
        phase1_avwap_context: {
          data_date: "2026-07-16", freshness: "fresh", dataset: "phase1_daily_ohlcv_amount", adjustment_mode: "unadjusted",
          anchors: {
            swing_low_60d: { available: true, avwap: 1010 },
            breakout_20d: { available: true, avwap: 1060 },
          },
        },
      },
      data_dates: { ohlcv: "2026-07-16" },
      matched_rules: [
        {
          rule_id: "support_retest_ma20",
          label: "收盤維持在關鍵均線附近",
          details: { close: 1085, ma20: 1048 },
        },
      ],
      background_context_labels: [],
    },
  ],
};

export const radarEtfExitCandidate = {
  ...radarRun.candidates[0],
  risk_labels: ["flow_conflict"],
  score_breakdown: { risk_penalties: [{
    rule_code: "risk_active_etf_exit", label: "flow_conflict", score_adjustment: -8,
    reason: "多檔主動式 ETF 同步減持", details: { fund_count: 2 },
  }] },
};

export const activeEtfDaily = {
  data_date: "2026-08-28",
  available_dates: ["2026-08-28", "2026-08-27"],
  generated_at: "2026-08-31T08:05:00+08:00",
  expected_funds: 5,
  covered_funds: 3,
  summary: {
    changed_funds: 3,
    changed_stocks: 4,
    changed_rows: 5,
    additions: 2,
    increases: 2,
    decreases: 1,
    removals: 0,
  },
  funds: [
    {
      fund_code: "00985A",
      name: "野村臺灣智慧優選主動式ETF",
      category: "國內成分證券ETF",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
      status: "ready",
      verification_status: "verified",
      source_count: 2,
      verification_reason: "share_inventory_match",
      sources: [
        {
          source_provider: "issuer_official",
          source_url: "https://www.nomurafunds.com.tw/ETFWEB/product-description?fundNo=00985A",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T07:58:01+08:00",
          payload_hash: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
        },
        {
          source_provider: "moneydj",
          source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T07:58:00+08:00",
          payload_hash: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
        },
      ],
      evidence_periods: [
        {
          period: "current",
          data_date: "2026-08-28",
          verification_status: "verified",
          source_count: 2,
          verification_reason: "share_inventory_match",
          sources: [
            {
              source_provider: "issuer_official",
              source_url: "https://www.nomurafunds.com.tw/ETFWEB/product-description?fundNo=00985A",
              data_date: "2026-08-28",
              fetched_at: "2026-08-31T07:58:01+08:00",
              payload_hash: "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            },
            {
              source_provider: "moneydj",
              source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
              data_date: "2026-08-28",
              fetched_at: "2026-08-31T07:58:00+08:00",
              payload_hash: "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            },
          ],
        },
        {
          period: "previous",
          data_date: "2026-08-27",
          verification_status: "single_source",
          source_count: 1,
          verification_reason: "official_source_unsupported",
          sources: [
            {
              source_provider: "moneydj",
              source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
              data_date: "2026-08-27",
              fetched_at: "2026-08-30T07:58:00+08:00",
              payload_hash: "1212121212121212121212121212121212121212121212121212121212121212",
            },
          ],
        },
      ],
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      latest_data_date: "2026-08-28",
      fetched_at: "2026-08-31T07:58:00+08:00",
      change_count: 2,
      common_scale_ratio: 1.04,
    },
    {
      fund_code: "00980A",
      name: "野村臺灣智慧優選主動式ETF",
      category: "國內成分證券ETF",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00980A.TW",
      status: "ready",
      verification_status: "verified",
      source_count: 2,
      verification_reason: "share_inventory_match",
      sources: [
        {
          source_provider: "issuer_official",
          source_url: "https://www.nomurafunds.com.tw/ETFWEB/product-description?fundNo=00980A",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T07:59:01+08:00",
          payload_hash: "cccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccccc",
        },
        {
          source_provider: "moneydj",
          source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00980A.TW",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T07:59:00+08:00",
          payload_hash: "dddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddddd",
        },
      ],
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      latest_data_date: "2026-08-28",
      fetched_at: "2026-08-31T07:59:00+08:00",
      change_count: 2,
      common_scale_ratio: 1.01,
    },
    {
      fund_code: "00982A",
      name: "主動群益台灣強棒",
      category: "國內成分證券ETF",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00982A.TW",
      status: "ready",
      verification_status: "single_source",
      source_count: 1,
      verification_reason: "official_source_unsupported",
      sources: [
        {
          source_provider: "moneydj",
          source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00982A.TW",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T08:00:00+08:00",
          payload_hash: "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
        },
      ],
      evidence_periods: [
        {
          period: "current",
          data_date: "2026-08-28",
          verification_status: "single_source",
          source_count: 1,
          verification_reason: "official_source_unsupported",
          sources: [
            {
              source_provider: "moneydj",
              source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00982A.TW",
              data_date: "2026-08-28",
              fetched_at: "2026-08-31T08:00:00+08:00",
              payload_hash: "eeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeeee",
            },
          ],
        },
        {
          period: "previous",
          data_date: "2026-08-27",
          verification_status: "single_source",
          source_count: 1,
          verification_reason: "official_source_unsupported",
          sources: [
            {
              source_provider: "moneydj",
              source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00982A.TW",
              data_date: "2026-08-27",
              fetched_at: "2026-08-30T08:00:00+08:00",
              payload_hash: "3434343434343434343434343434343434343434343434343434343434343434",
            },
          ],
        },
      ],
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      latest_data_date: "2026-08-28",
      fetched_at: "2026-08-31T08:00:00+08:00",
      change_count: 1,
      common_scale_ratio: 1.02,
    },
    {
      fund_code: "00983A",
      name: "測試來源衝突基金",
      category: "國內成分證券ETF",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00983A.TW",
      status: "source_conflict",
      verification_status: "conflict",
      source_count: 2,
      verification_reason: "holding_mismatch",
      sources: [
        {
          source_provider: "issuer_official",
          source_url: "https://issuer.example/00983A",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T08:01:01+08:00",
          payload_hash: "ffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffffff",
        },
        {
          source_provider: "moneydj",
          source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00983A.TW",
          data_date: "2026-08-28",
          fetched_at: "2026-08-31T08:01:00+08:00",
          payload_hash: "1111111111111111111111111111111111111111111111111111111111111111",
        },
      ],
      data_date: "2026-08-28",
      previous_date: null,
      latest_data_date: "2026-08-28",
      fetched_at: "2026-08-31T08:01:00+08:00",
      change_count: 0,
      common_scale_ratio: null,
    },
    {
      fund_code: "00409A",
      name: "測試尚未更新基金",
      category: "國內成分證券ETF",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00409A.TW",
      status: "missing",
      verification_status: null,
      source_count: 0,
      verification_reason: null,
      sources: [],
      data_date: null,
      previous_date: null,
      latest_data_date: "2026-08-27",
      fetched_at: null,
      change_count: 0,
      common_scale_ratio: null,
    },
  ],
  changes: [
    {
      action: "added",
      fund_code: "00985A",
      fund_name: "野村臺灣智慧優選主動式ETF",
      symbol: "2330.TW",
      name: "台積電",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
      verification_status: "single_source",
      source_count: 1,
      fetched_at: "2026-08-31T07:58:00+08:00",
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      current_shares: 800000,
      previous_shares: 0,
      share_delta: 800000,
      share_delta_pct: null,
      current_weight_pct: "8.25",
      previous_weight_pct: "0",
      weight_delta_pct_points: "8.25",
      relative_share_change_pct: null,
      likely_fund_scale_change: false,
    },
    {
      action: "increased",
      fund_code: "00985A",
      fund_name: "野村臺灣智慧優選主動式ETF",
      symbol: "2454.TW",
      name: "聯發科",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00985A.TW",
      verification_status: "single_source",
      source_count: 1,
      fetched_at: "2026-08-31T07:58:00+08:00",
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      current_shares: 520000,
      previous_shares: 500000,
      share_delta: 20000,
      share_delta_pct: "4",
      current_weight_pct: "6.45",
      previous_weight_pct: "6.32",
      weight_delta_pct_points: "0.13",
      relative_share_change_pct: "0",
      likely_fund_scale_change: true,
    },
    {
      action: "added",
      fund_code: "00980A",
      fund_name: "野村臺灣智慧優選主動式ETF",
      symbol: "2330.TW",
      name: "台積電",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00980A.TW",
      verification_status: "verified",
      source_count: 2,
      fetched_at: "2026-08-31T07:59:00+08:00",
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      current_shares: 320000,
      previous_shares: 0,
      share_delta: 320000,
      share_delta_pct: null,
      current_weight_pct: "4.70",
      previous_weight_pct: "0",
      weight_delta_pct_points: "4.70",
      relative_share_change_pct: null,
      likely_fund_scale_change: false,
    },
    {
      action: "decreased",
      fund_code: "00980A",
      fund_name: "野村臺灣智慧優選主動式ETF",
      symbol: "2317.TW",
      name: "鴻海",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00980A.TW",
      verification_status: "verified",
      source_count: 2,
      fetched_at: "2026-08-31T07:59:00+08:00",
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      current_shares: 460000,
      previous_shares: 500000,
      share_delta: -40000,
      share_delta_pct: "-8",
      current_weight_pct: "3.61",
      previous_weight_pct: "3.95",
      weight_delta_pct_points: "-0.34",
      relative_share_change_pct: "-8.91",
      likely_fund_scale_change: false,
    },
    {
      action: "increased",
      fund_code: "00982A",
      fund_name: "主動群益台灣強棒",
      symbol: "2881.TW",
      name: "富邦金",
      source_provider: "moneydj",
      source_url: "https://www.moneydj.com/ETF/X/Basic/Basic0007.xdjhtm?etfid=00982A.TW",
      verification_status: "single_source",
      source_count: 1,
      fetched_at: "2026-08-31T08:00:00+08:00",
      data_date: "2026-08-28",
      previous_date: "2026-08-27",
      current_shares: 120000,
      previous_shares: 100000,
      share_delta: 20000,
      share_delta_pct: "20",
      current_weight_pct: "2.40",
      previous_weight_pct: "2.05",
      weight_delta_pct_points: "0.35",
      relative_share_change_pct: "17.65",
      likely_fund_scale_change: false,
    },
  ],
  consensus: [
    {
      symbol: "2330.TW",
      name: "台積電",
      direction: "increase",
      fund_count: 2,
      added_count: 2,
      increased_count: 0,
      decreased_count: 0,
      removed_count: 0,
    },
    {
      symbol: "2454.TW",
      name: "聯發科",
      direction: "increase",
      fund_count: 1,
      added_count: 0,
      increased_count: 1,
      decreased_count: 0,
      removed_count: 0,
    },
    {
      symbol: "2317.TW",
      name: "鴻海",
      direction: "decrease",
      fund_count: 1,
      added_count: 0,
      increased_count: 0,
      decreased_count: 1,
      removed_count: 0,
    },
    {
      symbol: "2881.TW",
      name: "富邦金",
      direction: "increase",
      fund_count: 1,
      added_count: 0,
      increased_count: 1,
      decreased_count: 0,
      removed_count: 0,
    },
  ],
};

const sentinelDate = "2026-07-16";

export function sentinelItem(symbol: string, sort_order: number): SentinelItem {
  const item: SentinelItem = {
    symbol, sort_order, created_at: "2026-07-16T10:00:00Z", as_of_date: sentinelDate,
    name: null, close: null, previous_close: null, change_pct: null, ma20: null, volume: null,
    avwap_freshness: "missing", avwap_anchors: [], institutional_net_shares: null,
    institutional_sell_volume_pct: null, alerts: [], red_flags: [], status: "data_gap",
  };
  if (symbol === "3661.TW") {
    return { ...item, name: "世芯-KY", close: 3100, previous_close: 3100, change_pct: 0,
      avwap_freshness: "fresh", avwap_anchors: [
        { anchor_key: "swing_low_60d", label: "60 日低點 AVWAP", avwap: 2950, anchor_date: "2026-06-09", broken: false },
        { anchor_key: "high_volume_60d", label: "60 日大量 AVWAP", avwap: 3020, anchor_date: "2026-06-18", broken: false },
      ],
      ma20: 3000, institutional_net_shares: 0, volume: 500000, status: "watch" };
  }
  if (symbol !== "2330.TW") return item;
  return {
    ...item, name: "台積電", close: 980, previous_close: 1000, change_pct: -2, ma20: 1020,
    volume: 1000000, institutional_net_shares: -62000, institutional_sell_volume_pct: 6.2,
    avwap_freshness: "fresh", avwap_anchors: [
      { anchor_key: "swing_low_60d", label: "60 日低點 AVWAP", avwap: 990, anchor_date: "2026-06-09", broken: true },
      { anchor_key: "high_volume_60d", label: "60 日大量 AVWAP", avwap: 960, anchor_date: "2026-06-18", broken: false },
    ],
    status: "alert",
    alerts: [
      { code: "below_ma20", severity: "critical", label: "跌破 MA20 1020", detail: "收盤 980 低於 20 日均線 1020" },
      { code: "below_avwap_swing_low_60d", severity: "critical", label: "跌破 60 日低點 AVWAP 990", detail: "收盤 980 低於60 日低點 AVWAP 990" },
      { code: "institutional_net_selling", severity: "critical", label: "法人賣超達成交量 6.2%", detail: "當日三大法人淨賣超 62,000 股，佔成交量 6.2%" },
      { code: "red_flag_revenue_severe_contraction", severity: "critical", label: "月營收重摔", detail: "月營收較去年同期下滑至少 20%" },
      { code: "red_flag_active_etf_sync_sell", severity: "warning", label: "主動式 ETF 同步減持", detail: "多檔主動式 ETF 減持且沒有增持" },
    ],
  };
}

export function monthlyCalibration(month: string | null = null): DailyRadarMonthlyCalibrationResponse {
  const months = ["2026-11", "2026-10"];
  const selected = month ?? months[0];
  const latest = selected === months[0];
  function report(track: MonthlyCalibrationTrackReport["track"]): MonthlyCalibrationTrackReport | null {
    if (!months.includes(selected)) return null;
    const radar = track === "daily_radar_rule_review";
    const version = radar ? "daily-radar-rule-review-v6" : "general-analysis-confidence-review-v7";
    const title = radar ? "規則覆核" : "信心校準";
    const samples = (latest ? 120 : 80) + (radar ? 0 : 10);
    const reason = radar ? "insufficient_mature_months" : "baseline_replay_mismatch";
    const eligible = radar ? (latest ? false : null) : latest;
    const evaluated = radar ? ["2026-07", "2026-08", "2026-09"]
      : ["2026-04", "2026-05", "2026-06", "2026-07", "2026-08", "2026-09"];
    return {
      report_month: selected, market: "TW", track, report_version: version,
      generated_at: latest ? "2026-12-05T20:30:00Z" : "2026-11-05T20:30:00Z",
      summary: {
        report_version: version, automation_eligible: eligible,
        recommended_action: radar ? (latest ? "insufficient_sample_keep_current_tier" : "new_action_code") : null,
        decision_status: eligible === null ? null : eligible ? "eligible" : reason,
        evaluated_months: evaluated, training_months: evaluated.slice(0, -1), holdout_months: evaluated.slice(-1),
        sample_count: samples, validated_coverage: latest ? 0.95 : null, replay_coverage: latest ? 1 : 0,
        blocking_reasons: eligible === null ? ["new_gate_code"] : eligible ? [] : [reason],
      },
      report_markdown: `# ${selected} ${title}\n\n樣本數：${samples}\n\n${"a".repeat(96)}\n`,
      report_json: { metadata: { report_version: version } },
    };
  }
  return {
    available_months: months, selected_month: selected,
    daily_radar_rule_review: report("daily_radar_rule_review"),
    general_analysis_calibration: report("general_analysis_calibration"),
  };
}

interface ApiMockOptions {
  usersByToken?: Record<string, unknown>;
  googleCodeDelayMs?: number;
  dailyRadar?: unknown | null;
  earlyFlash?: unknown;
  sentinelItems?: SentinelItem[];
  activeEtfDaily?: unknown | null;
  analyzeResult?: unknown;
  analyzeResponsesBySymbol?: Record<string, MockResponse>;
  requestLog?: string[];
  requestBodies?: unknown[];
}

interface MockResponse {
  body: unknown;
  status?: number;
  headers?: Record<string, string>;
}

function json(route: Route, body: unknown, status = 200, headers?: Record<string, string>) {
  return route.fulfill({
    status,
    headers,
    contentType: "application/json",
    body: JSON.stringify(body),
  });
}

export async function installApiMocks(page: Page, options: ApiMockOptions = {}) {
  const dailyRadar = options.dailyRadar === undefined ? null : options.dailyRadar;
  const activeEtfResponse = options.activeEtfDaily === undefined ? null : options.activeEtfDaily;
  const analyzeResult = options.analyzeResult ?? quickAnalyzeResult;
  const pins = [...(options.sentinelItems ?? [])];

  await page.route("https://accounts.google.com/**", (route) => route.abort());
  await page.route(`${API_ORIGIN}/**`, async (route) => {
    const request = route.request();
    const url = new URL(request.url());
    const method = request.method();
    const pathname = url.pathname;
    options.requestLog?.push(`${method} ${pathname}`);
    if (request.postData()) options.requestBodies?.push(request.postDataJSON());

    if (method === "GET" && pathname === "/auth/me") {
      const authorization = request.headers().authorization ?? "";
      const token = authorization.startsWith("Bearer ") ? authorization.slice("Bearer ".length) : "";
      return json(route, options.usersByToken?.[token] ?? testUser);
    }
    if (method === "POST" && pathname === "/auth/google/code") {
      if (options.googleCodeDelayMs) {
        await new Promise((resolve) => setTimeout(resolve, options.googleCodeDelayMs));
      }
      return json(route, { access_token: "e2e-google-code-token", user: testUser });
    }
    if (method === "POST" && pathname === "/analyze") {
      const body = request.postDataJSON() as { symbol?: string };
      const symbolResponse = body.symbol ? options.analyzeResponsesBySymbol?.[body.symbol] : undefined;
      return symbolResponse
        ? json(route, symbolResponse.body, symbolResponse.status ?? 200, symbolResponse.headers)
        : json(route, analyzeResult);
    }
    if (method === "GET" && pathname === "/daily-radar/calibration/monthly") {
      return json(route, monthlyCalibration(url.searchParams.get("month")));
    }
    if (method === "GET" && pathname === "/daily-radar/early-flash") {
      return json(route, options.earlyFlash ?? {
        status: "none", market: "TW", run_date: null, generated_at: null, market_overview: {},
        candidates: [], formal_published: false, formal_run_id: null, evening_review: null,
      });
    }
    if (method === "GET" && pathname === "/daily-radar/latest") {
      return dailyRadar
        ? json(route, dailyRadar)
        : json(route, { detail: "No public Daily Radar run is available." }, 404);
    }
    if (method === "GET" && pathname === "/sentinel") {
      return json(route, { max_symbols: 20, count: pins.length, as_of_date: sentinelDate, items: pins });
    }
    if (method === "POST" && pathname === "/sentinel") {
      const symbol = request.postDataJSON().symbol.trim().toUpperCase();
      if (!/^[1-9][0-9]{3}\.(?:TW|TWO)$/.test(symbol)) {
        return json(route, { detail: "目前僅支援台灣上市（.TW）與上櫃（.TWO）個股，不支援 ETF、權證或特別股分析" }, 422);
      }
      const existing = pins.find(item => item.symbol === symbol);
      if (existing) return json(route, existing);
      if (pins.length >= 20) {
        return json(route, { code: "SENTINEL_LIMIT_REACHED", message: "最多只能釘選 20 檔標的，請先移除既有釘選再新增。" }, 409);
      }
      const item = sentinelItem(symbol, Math.max(0, ...pins.map(pin => pin.sort_order)) + 1);
      pins.push(item);
      return json(route, item, 201);
    }
    if (method === "DELETE" && pathname.startsWith("/sentinel/")) {
      const symbol = decodeURIComponent(pathname.slice("/sentinel/".length)).trim().toUpperCase();
      const index = pins.findIndex(item => item.symbol === symbol);
      if (index === -1) return json(route, { detail: "找不到此釘選標的。" }, 404);
      pins.splice(index, 1);
      return json(route, { deleted: true, symbol });
    }
    if (method === "GET" && pathname === "/active-etf-holdings/daily") {
      return activeEtfResponse
        ? json(route, activeEtfResponse)
        : json(route, { detail: { code: "active_etf_holdings_not_found" } }, 404);
    }

    return json(route, { detail: `Unhandled E2E route: ${method} ${pathname}` }, 404);
  });
}

export async function authenticate(page: Page, theme: "light" | "dark" = "dark") {
  await page.addInitScript(
    ({ selectedTheme }) => {
      localStorage.setItem("auth_token", "e2e-token");
      if (!localStorage.getItem("theme")) localStorage.setItem("theme", selectedTheme);
    },
    { selectedTheme: theme },
  );
}
